import asyncio
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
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
from gateway.call_observer import (
    CallObserver,
    CallObserverError,
    CallObserverFailureReason,
    ObservationContext,
)
from gateway.calls import Call
from gateway.intake import DuplicateResult
from gateway.live_directives import Directive
from gateway.native_checkpoint import NativeCheckpointObserver
from gateway.observation_fence import ObservationRevision
from gateway.observation_state import ObservationDisposition
from gateway.spoken_evidence import (
    CLOSE_QUESTION,
    HANDOFF_QUESTION,
    NORMAL_GOODBYE,
    OFF_TOPIC_GOODBYE,
    SAFETY_QUESTION,
    SAFETY_RECHECK_QUESTION,
    TRANSFER_ANNOUNCEMENT,
    issue_review_prompt,
)
from gateway.workflow import WorkflowPhase
from gateway.workflow_actions import WorkflowActions
from gateway.workflow_runtime import WorkflowRuntime
from tests.support import TEXT_UPDATES_QUESTION
from tests.test_gateway_call_observer import comparison, observation, question_assessment

STATUS_LINE = "Report this work order now"
# Synthetic transcripts arrive at once, so there is nothing to wait for.
settle_at_once = patch("gateway.farewell._SETTLED_SECONDS", 0.01)


class GroundedCheckpointInterpreter:
    def __init__(self, responses):
        self.responses = responses
        self.sources = []
        self.validator = CallObserver(None, agent_name="fixture", agent_version="1")
        # Fixtures name the duplicates; the fake verifier answers from that.
        self.duplicate_ids = {
            order_id
            for response in responses.values()
            for order_id in response.get("duplicate_order_ids", ())
        }
        self.verify_duplicates = AsyncMock(side_effect=lambda description, orders: tuple(
            comparison(
                description, order,
                "same_issue" if order.order_id in self.duplicate_ids else "different_issue",
            )
            for order in orders
        ))

    async def interpret(self, source):
        self.sources.append(source)
        value = dict(self.responses[source.utterance])
        value.pop("duplicate_order_ids", None)
        if value.get("question_assessment") is None:
            # Like the real observer, report which question an answer belongs to.
            kind = (
                "sms" if value.get("sms_decision") is not None
                else "review" if value.get("review_decision") is not None
                else "safety" if source.expected_answer == "safety"
                and value.get("safety") == "no_danger"
                else None
            )
            if kind is not None:
                value["question_assessment"] = question_assessment(kind)
        closing_question = (
            value.get("question_assessment") is not None
            and value["question_assessment"]["kind"] in {"close", "handoff"}
        )
        questions = []
        if value.get("question_assessment") is not None:
            questions = [
                entry for entry in source.conversation
                if entry.role == "assistant" and entry.issue_revision == source.issue_revision
            ]
            if value["question_assessment"]["kind"] != "safety":
                questions = questions[-1:]
        return self.validator._validate(source, {
            **value, "turn_id": source.turn_id,
            "question_event_ids": [identifier for entry in questions for identifier in entry.event_ids],
            "answer_event_ids": list(source.transcript_event_ids) if (
                value.get("review_decision") is not None or value.get("sms_decision") is not None
                or (source.expected_answer == "safety" and value.get("safety") == "no_danger")
                or value.get("question_assessment") is not None
            ) else [],
            "close_basis": (
                "question" if closing_question
                else "explicit" if value.get("close_decision") == "finish" else None
            ),
            "close_evidence": source.utterance if (
                closing_question or value.get("close_decision") == "finish"
            ) else None,
            "consecutive_off_topic_turns": value.get("consecutive_off_topic_turns", 0),
        })


def address_facts(**values):
    return {
        field: [{"state": "provided", "value": value, "evidence": value, "match": "matched"}]
        for field, value in values.items()
    }


class NativeCheckpointRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.revision = ObservationRevision(1, 3, 1)
        self.validator = CallObserver(None, agent_name="fixture", agent_version="1")
        self.interpreter = AsyncMock()
        self.sink = AsyncMock()
        self.observer = NativeCheckpointObserver(
            "call", self.interpreter, self.sink, lambda: self.revision,
            expected_answer=lambda: "review",
            context=lambda: ObservationContext(request_revision=3),
        )

    def fragment(self, identifier, text, start, *, caller=False, end=None):
        event = {
            "event_id": identifier, "delta": text,
            "start_ms": start, "end_ms": start + 10 if end is None else end,
        }
        (self.observer.feed if caller else self.observer.feed_output)(event)

    def review(self, source, **changes):
        return self.validator._validate(source, {
            **observation(
                intent=None, issue_description=None, review_decision="approve",
                question_assessment=question_assessment("review"),
            ),
            "turn_id": source.turn_id,
            "question_event_ids": [
                identifier for entry in source.conversation if entry.role == "assistant"
                for identifier in entry.event_ids
            ],
            "answer_event_ids": list(source.transcript_event_ids),
            "close_basis": None, "close_evidence": None,
            **changes,
        })

    def current_review(self):
        self.revision = ObservationRevision(1, 4, 2)
        self.fragment("current-question", "Doors open on floor three, is that right?", 300)
        self.fragment("current-answer", "Yes, that's right", 400, caller=True)
        self.observer.prepare_checkpoint("checkpoint")

    async def test_mixed_issue_questions_recover_current_review_and_original_source_identity(self):
        self.fragment("old-question", "Doors open, is that right?", 100)
        self.current_review()
        sources = []

        async def interpret(source):
            sources.append(source)
            return self.review(source)

        self.interpreter.interpret.side_effect = interpret
        address = CustomerAddress("100", "Oak Street", "Chicago")
        orders = (OpenOrder("OP-1", "Broken light", "OPEN"),)
        self.assertTrue(await self.observer.checkpoint(
            "checkpoint", reference_address=address, reference_orders=orders,
            issue_description="Doors open on floor three",
        ))
        self.assertEqual(len(sources), 2)
        self.assertEqual(
            [entry.event_ids for entry in sources[1].conversation],
            [("current-question",), ("current-answer",)],
        )
        self.assertIs(sources[1].reference_address, address)
        self.assertIs(sources[1].reference_orders, orders)
        self.assertEqual(sources[1].current_issue_description, "Doors open on floor three")
        candidate, result = self.sink.observed.await_args.args
        self.assertIs(result.source, sources[0])
        self.assertEqual(candidate.text, result.source.utterance)
        self.assertEqual(candidate.event_ids, result.source.transcript_event_ids)
        self.assertEqual(result.observation.review_decision, "approve")
        self.assertEqual(result.question_event_ids, ("current-question",))
        self.assertEqual((candidate.start_ms, candidate.end_ms), (400, 410))
        self.sink.unavailable.assert_not_awaited()

    async def test_earlier_answer_is_not_paired_with_later_clarification(self):
        self.fragment("old-question", "Doors open, is that right?", 100)
        self.fragment("old-answer", "Yes", 200, caller=True)
        self.fragment("current-question", "And on floor three, correct?", 300)
        self.fragment("current-answer", "Correct", 400, caller=True)
        self.observer.prepare_checkpoint("checkpoint")
        sources = []

        async def interpret(source):
            sources.append(source)
            return self.review(source, question_event_ids=["current-question"])

        self.interpreter.interpret.side_effect = interpret
        self.assertTrue(await self.observer.checkpoint("checkpoint"))
        self.assertEqual(len(sources), 2)
        self.assertEqual(sources[1].utterance, "Correct")
        self.assertEqual(sources[1].transcript_event_ids, ("current-answer",))
        candidate, result = self.sink.observed.await_args.args
        self.assertIs(result.source, sources[0])
        self.assertEqual(result.source.utterance, "YesCorrect")
        self.assertEqual(candidate.start_ms, 400)
        self.assertEqual(result.observation.review_decision, "approve")
        self.sink.unavailable.assert_not_awaited()

    async def test_recovery_failure_or_unusable_meaning_never_authorizes_approval(self):
        for mode in ("error", "timeout", "malformed", "uncertain", "missing"):
            with self.subTest(mode=mode):
                self.setUp()
                self.current_review()
                attempts = 0

                async def interpret(source, mode=mode):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1 or mode == "error":
                        raise CallObserverError(
                            "Invalid question", reason=CallObserverFailureReason.QUESTION_PROVENANCE,
                        )
                    if mode == "timeout":
                        await asyncio.sleep(1)
                    assessment = (
                        {"kind": "invalid"} if mode == "malformed" else None if mode == "missing"
                        else question_assessment("review", complete=False)
                    )
                    return self.review(source, question_assessment=assessment)

                self.interpreter.interpret.side_effect = interpret
                timeout = asyncio.timeout
                with patch(
                    "gateway.native_checkpoint.asyncio.timeout",
                    side_effect=lambda seconds, timeout=timeout: timeout(
                        0.01 if seconds == 8 else seconds,
                    ),
                ):
                    if mode in {"error", "timeout"}:
                        with self.assertRaises(CallObserverError):
                            await self.observer.checkpoint("checkpoint")
                        self.sink.unavailable.assert_awaited_once()
                        self.sink.observed.assert_not_awaited()
                    else:
                        self.assertTrue(await self.observer.checkpoint("checkpoint"))
                        result = self.sink.observed.await_args.args[1]
                        self.assertIsNone(result.observation.review_decision)
                self.assertEqual(attempts, 2)

    async def test_ineligible_question_or_reply_cannot_be_repaired_by_guessing(self):
        for mode in ("old-issue", "old-generation", "old-request", "overlap", "no-question"):
            with self.subTest(mode=mode):
                self.setUp()
                if mode != "no-question":
                    self.fragment("question", "Is that right?", 100, end=210 if mode == "overlap" else 110)
                if mode == "old-issue":
                    self.revision = replace(self.revision, issue_revision=2)
                elif mode == "old-generation":
                    self.revision = replace(self.revision, generation=2)
                elif mode == "old-request":
                    self.revision = replace(self.revision, workflow_revision=4)
                    self.observer._context = lambda: ObservationContext(request_revision=4)
                self.fragment("answer", "Yes", 200, caller=True)
                self.observer.prepare_checkpoint("checkpoint")
                self.interpreter.interpret.side_effect = CallObserverError(
                    "Invalid question", reason=CallObserverFailureReason.QUESTION_PROVENANCE,
                )
                with self.assertRaises(CallObserverError):
                    await self.observer.checkpoint("checkpoint")
                self.interpreter.interpret.assert_awaited_once()
                self.sink.observed.assert_not_awaited()

    async def test_newer_delegation_supersedes_pending_recovery(self):
        self.current_review()
        started, release = asyncio.Event(), asyncio.Event()
        attempts = 0

        async def interpret(source):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise CallObserverError(
                    "Invalid question", reason=CallObserverFailureReason.QUESTION_PROVENANCE,
                )
            started.set()
            await release.wait()
            return self.review(source)

        self.interpreter.interpret.side_effect = interpret
        task = asyncio.create_task(self.observer.checkpoint("checkpoint"))
        await asyncio.wait_for(started.wait(), 1)
        self.fragment("correction", "Actually, floor four", 500, caller=True)
        self.observer.prepare_checkpoint("newer-checkpoint")
        release.set()
        self.assertFalse(await task)
        self.sink.observed.assert_not_awaited()
        self.sink.unavailable.assert_not_awaited()

    async def test_reported_danger_bypasses_routine_recovery(self):
        self.fragment("question", "Is anyone hurt?", 100)
        self.fragment("answer", "Someone is hurt", 200, caller=True)
        self.observer.prepare_checkpoint("checkpoint")

        async def interpret(source):
            return self.review(
                source, safety="danger", safety_evidence="Someone is hurt",
                question_assessment=None,
            )

        self.interpreter.interpret.side_effect = interpret
        self.assertTrue(await self.observer.checkpoint("checkpoint"))
        self.interpreter.interpret.assert_awaited_once()
        self.assertEqual(self.sink.observed.await_args.args[1].observation.safety, "danger")


@settle_at_once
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

    def native_runtime(self, responses, *, provider=None, farewell_judge=None):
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
            self.call, client, self.send, call_context=customer,
            duplicate_verifier=client.verify_duplicates, farewell_judge=farewell_judge, **kwargs,
        )
        if actions is not None:
            actions.runtime = runtime
        return runtime, client, backend

    async def test_farewell_spoken_by_the_agent_is_not_requested_again(self):
        judge = AsyncMock(return_value=True)
        runtime, _, _ = self.native_runtime({}, farewell_judge=judge)
        expected = runtime.workflow.snapshot

        self.native_fragment(runtime, "Cheerio, mind how you go.", 100, caller=False)
        self.assertTrue(await runtime.announce_terminal(
            Directive.NORMAL_GOODBYE, expected, timeout=0.01
        ))
        self.assertTrue(self.events.empty())
        judge.assert_awaited_once_with((("assistant", "Cheerio, mind how you go."),))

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

    async def test_yes_to_a_reworded_close_question_is_accepted(self):
        text = "Status at 100 Oak Street"
        runtime, _, _ = self.native_runtime({
            text: observation(
                intent="status", issue_description=None,
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            "Yes, one more": observation(
                intent=None, issue_description=None, close_decision="continue",
                question_assessment=question_assessment("close"),
            ),
        })
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.next_native_event(lambda event: STATUS_LINE in event.get("content", ""))
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.phase is not WorkflowPhase.CALL_CLOSE:
                    await asyncio.sleep(0)
            self.native_fragment(runtime, "Need a hand with anything more?", 2000, caller=False)
            self.native_fragment(runtime, "Yes, one more", 3000)
            await self.native_delegate(runtime, "native-2", offset=3500)
            async with asyncio.timeout(1):
                while runtime.workflow.snapshot.phase is WorkflowPhase.CALL_CLOSE:
                    await asyncio.sleep(0.01)
            self.assertFalse(task.done())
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
                "question_assessment": question_assessment("close"),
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

    async def ask(self, runtime, prompt, start, *, spoken_text=None):
        event = await self.next_native_event(
            lambda event: (
                "text-message channel" if prompt == TEXT_UPDATES_QUESTION else prompt
            ) in event.get("content", "")
        )
        runtime.feed_output({
            "type": "session.thinking.appended", "client_event_id": event["event_id"],
            "end_ms": start - 100,
        })
        self.native_fragment(runtime, spoken_text or prompt, start, caller=False)
        runtime.observer.state.native_delegation_received()
        await asyncio.sleep(0.01)

    async def test_native_intake_creates_only_after_every_gate(self):
        await self.check_native_intake(semantic=False)

    async def test_semantic_prompts_support_intake_and_closing_without_scripted_wording(self):
        for offer in (
            "Should we text you progress messages for this job?",
            "Would you prefer to hear about the repair by text?",
            "Can we send you text messages when there's news?",
        ):
            with self.subTest(offer=offer):
                self.setUp()
                await self.check_native_intake(semantic=True, text_offer=offer)

    async def check_native_intake(self, *, semantic, text_offer=None):
        text = "New issue at 100 Oak Street: broken motor"
        runtime, client, backend = self.native_runtime({
            text: observation(
                issue_description="Broken motor",
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            "Nobody is in danger": observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="Nobody is in danger", duplicate_order_ids=[],
                question_assessment=question_assessment("safety") if semantic else None,
            ),
            "That's correct": observation(
                intent=None, issue_description=None, review_decision="approve",
                question_assessment=question_assessment("review") if semantic else None,
            ),
            "Yes please": observation(
                intent=None, issue_description=None, sms_decision="accept",
                question_assessment=question_assessment("sms") if semantic else None,
            ),
            "Nothing else": observation(
                intent=None, issue_description=None, close_decision="finish",
                question_assessment=question_assessment("close"),
            ),
        })
        self.intake_backend(backend, (OpenOrder("OP-1", "Broken light", "OPEN"),))
        order_id = "DEMO-" + backend.open.return_value.context_id + "-1"
        backend.create_order.return_value = CreatedOrder(order_id, "OPEN")
        backend.close.return_value = order_id
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(
                runtime, SAFETY_QUESTION, 1000,
                spoken_text=(
                    "Before we continue with this elevator, is anyone trapped, hurt, or in danger?"
                    if semantic else None
                ),
            )
            if semantic:
                self.assertIsNone(runtime.workflow.snapshot.intake.safety_question_sequence)
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "Nobody is in danger", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            await self.ask(
                runtime, issue_review_prompt("Broken motor"), 2000,
                spoken_text="You reported a broken motor. Have I got that right?" if semantic
                else None,
            )
            if semantic:
                self.assertIsNone(runtime.workflow.snapshot.intake.review_sequence)
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "That's correct", 2200)
            await self.native_delegate(runtime, "native-3", offset=2300)
            await self.ask(
                runtime, TEXT_UPDATES_QUESTION, 3000,
                spoken_text=text_offer if semantic
                else None,
            )
            if semantic:
                self.assertIsNone(runtime.workflow.snapshot.intake.text_offer_sequence)
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "Yes please", 3200)
            await self.native_delegate(runtime, "native-4", offset=3300)
            await self.next_native_event(
                lambda event: "work order was created" in event.get("content", "")
            )
            self.assertEqual(len(client.sources), 4)
            # The gateway labels what it last asked; the wording is the voice agent's.
            self.assertEqual(
                [source.expected_answer for source in client.sources[1:]],
                ["safety", "review", "sms"],
            )
            backend.verify_address.assert_awaited_once()
            backend.safety_event.assert_awaited()
            backend.review.assert_awaited_once()
            backend.text_choice.assert_awaited_once()
            backend.create_order.assert_awaited_once()
            client.verify_duplicates.assert_awaited_once()
            if semantic:
                closed = asyncio.Event()

                async def close(snapshot):
                    closed.set()
                    return True

                runtime._on_normal_close = close
                interpret = client.interpret

                async def trailing_transcript(source):
                    # Transcript fragments keep arriving while the observer runs.
                    self.native_fragment(runtime, ".", 4220)
                    return await interpret(source)

                client.interpret = trailing_transcript
                self.native_fragment(
                    runtime, "Anything more you'd like a hand with?", 4000, caller=False,
                )
                self.native_fragment(runtime, "Nothing else", 4200)
                await self.native_delegate(runtime, "native-5", offset=4300)
                await asyncio.wait_for(closed.wait(), 1)
                self.assertEqual(len(client.sources), 5)
        finally:
            await self.stop(runtime, task)

    async def test_native_duplicate_reports_the_matching_order_without_creating(self):
        text = "New issue at 100 Oak Street: broken motor"
        runtime, client, backend = self.native_runtime({
            text: observation(
                issue_description="Broken motor",
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            "Nobody is in danger": observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="Nobody is in danger", duplicate_order_ids=["OP-1"],
            ),
        })
        self.intake_backend(backend, (
            OpenOrder("OP-1", "Broken motor", "OPEN"),
            OpenOrder("OP-2", "Broken light", "OPEN"),
        ))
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
            # Every open order is compared, then the claimed match is judged again.
            self.assertEqual(
                [[order.order_id for order in args.args[1]]
                 for args in client.verify_duplicates.await_args_list],
                [["OP-1", "OP-2"], ["OP-1"]],
            )
            backend.create_order.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_partial_safety_question_asks_only_missing_aspects(self):
        text = "New issue at 100 Oak Street: broken motor"
        runtime, client, backend = self.native_runtime({
            text: observation(
                issue_description="Broken motor",
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            "No": observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="No", duplicate_order_ids=[],
                question_assessment=question_assessment(
                    "safety", complete=False, safety_coverage=["entrapment"],
                ),
            ),
            "No, neither": observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="No, neither", duplicate_order_ids=[],
                question_assessment=question_assessment("safety"),
            ),
        })
        self.intake_backend(backend, ())
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(
                runtime, SAFETY_QUESTION, 1000, spoken_text="Is anyone unable to get out?",
            )
            self.native_fragment(runtime, "No", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            event = await self.next_native_event(
                lambda event: "unresolved safety aspects" in event.get("content", "")
            )
            self.assertIn("injury", event["content"])
            self.assertIn("immediate danger", event["content"])
            self.assertNotIn("entrapment", event["content"])
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
            backend.duplicate_snapshot.assert_not_awaited()
            backend.create_order.assert_not_awaited()
            self.native_fragment(
                runtime, "Is anyone injured or in any immediate danger?", 2000, caller=False,
            )
            self.native_fragment(runtime, "No, neither", 2200)
            await self.native_delegate(runtime, "native-3", offset=2300)
            await self.next_native_event(
                lambda event: "I have the issue documented" in event.get("content", "")
            )
            self.assertTrue(runtime.workflow.snapshot.intake.safety_cleared)
            self.assertEqual(len(client.sources), 3)
            client.verify_duplicates.assert_not_awaited()
            backend.create_order.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_missing_question_meaning_retries_once_and_preserves_valid_issue_facts(self):
        await self.check_question_retry("success")

    async def test_question_retry_failure_keeps_facts_without_authorizing_clearance(self):
        await self.check_question_retry("error")

    async def test_question_retry_timeout_keeps_facts_without_authorizing_clearance(self):
        timeout = asyncio.timeout
        with patch(
            "gateway.native_checkpoint.asyncio.timeout",
            side_effect=lambda seconds: timeout(0.01 if seconds == 8 else seconds),
        ):
            await self.check_question_retry("timeout")

    async def test_invalid_question_citations_recover_without_caller_clarification(self):
        await self.check_question_retry("provenance")

    async def check_question_retry(self, mode):
        text = "New issue at 100 Oak Street: broken motor"
        reply = "No; the motor is broken"
        runtime, client, backend = self.native_runtime({
            text: observation(
                issue_description="Broken motor",
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            reply: observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="No", duplicate_order_ids=[],
                question_assessment=question_assessment("safety"),
            ),
        })
        self.intake_backend(backend, ())
        interpret = client.interpret
        attempts = 0

        async def missing_meaning(source):
            nonlocal attempts
            if source.utterance != reply:
                return await interpret(source)
            attempts += 1
            if attempts == 1:
                client.sources.append(source)
                question = source.conversation[-2]
                return client.validator._validate(source, {
                    **observation(
                        intent=None, issue_description="Broken motor", safety="no_danger",
                        safety_evidence="No",
                    ),
                    "turn_id": source.turn_id,
                    "question_event_ids": (
                        ["nonexistent-question"] if mode == "provenance"
                        else list(question.event_ids)
                    ),
                    "answer_event_ids": list(source.transcript_event_ids),
                    "close_basis": None, "close_evidence": None,
                })
            if mode not in {"success", "provenance"}:
                client.sources.append(source)
                if mode == "error":
                    raise CallObserverError("semantic retry unavailable")
                await asyncio.sleep(1)
            return await interpret(source)

        client.interpret = missing_meaning
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(
                runtime, SAFETY_QUESTION, 1000,
                spoken_text="Is anybody unable to get out, injured, or facing an immediate risk?",
            )
            self.native_fragment(runtime, reply, 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            await self.next_native_event(
                lambda event: (
                    "I have the issue documented" if mode in {"success", "provenance"} else "Ask exactly"
                ) in event.get("content", "")
            )
            self.assertEqual(attempts, 2)
            self.assertEqual(len(client.sources), 3)
            self.assertEqual(
                runtime.observer.state.turns[-1].observation.issue_description, "Broken motor",
            )
            self.assertEqual(
                runtime.workflow.snapshot.intake.safety_cleared, mode in {"success", "provenance"},
            )
            if mode in {"success", "provenance"}:
                self.assertFalse(runtime.observer.state.pending_clarifications)
            else:
                backend.duplicate_snapshot.assert_not_awaited()
            backend.create_order.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_issue_update_repeats_duplicate_comparison_with_the_new_summary(self):
        description = "Elevator doors stuck open"
        revised = "Elevator doors stuck open on the third floor"
        text = "New issue at 100 Oak Street: elevator doors stuck open"
        update = "Also stuck on the third floor"
        order = OpenOrder("OP-1", "Elevator light broken", "OPEN")
        runtime, client, backend = self.native_runtime({
            text: observation(
                issue_description=description,
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            "Nobody is in danger": observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="Nobody is in danger", duplicate_order_ids=[],
            ),
            update: observation(
                intent=None, issue_description=revised, review_decision="change",
                safety_recheck_required=False, safety_recheck_evidence=update,
                question_assessment=question_assessment("review"),
            ),
        })
        self.intake_backend(backend, (order,))
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(runtime, SAFETY_QUESTION, 1000)
            self.native_fragment(runtime, "Nobody is in danger", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            await self.ask(runtime, issue_review_prompt(description), 2000)
            self.native_fragment(runtime, update, 2200)
            await self.native_delegate(runtime, "native-3", offset=2300)
            await self.next_native_event(
                lambda event: issue_review_prompt(revised, revised=True) in event.get("content", "")
            )
            self.assertEqual(runtime.workflow.snapshot.intake.description, revised)
            self.assertTrue(runtime.workflow.snapshot.intake.safety_cleared)
            self.assertFalse(runtime.observer.state.pending_clarifications)
            client.verify_duplicates.assert_awaited_with(revised, (order,))
            backend.create_order.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_semantic_handoff_consent_accepts_paraphrased_offer(self):
        text = "Status at 100 Oak Street"
        runtime, client, backend = self.native_runtime({
            text: observation(
                intent="status", issue_description=None,
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            "Yes please": observation(
                intent=None, issue_description=None, close_decision="continue",
                question_assessment=question_assessment("handoff"),
            ),
        })
        backend.verify_address.return_value = (
            False, replace(backend.open.return_value, revision=2),
        )
        transferred = asyncio.Event()

        async def transfer(snapshot):
            transferred.set()
            return True

        runtime._on_requested_transfer = transfer
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(
                runtime, HANDOFF_QUESTION, 1000,
                spoken_text="Shall I connect you with a colleague who can help?",
            )
            self.assertIsNone(runtime.workflow.snapshot.handoff_question_sequence)
            self.native_fragment(runtime, "Yes please", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            await asyncio.wait_for(transferred.wait(), 1)
            self.assertEqual(len(client.sources), 2)
            backend.open_orders.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_native_issue_update_rechecks_safety_without_requesting_restatement(self):
        await self.check_issue_update_rechecks_safety(recommendation=None)

    async def test_native_material_issue_update_follows_required_recheck_recommendation(self):
        await self.check_issue_update_rechecks_safety(recommendation=True)

    async def check_issue_update_rechecks_safety(self, *, recommendation):
        text = "New issue at 100 Oak Street: elevator doors stuck open"
        original = "Elevator doors stuck open"
        updated = "Elevator doors stuck open on the third floor"
        recheck = (
            "With that update, can you re-confirm if anyone is trapped, hurt, "
            "or in immediate danger?"
        )
        runtime, _, backend = self.native_runtime({
            text: observation(
                issue_description=original,
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            "Nobody is in danger": observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="Nobody is in danger", duplicate_order_ids=[],
            ),
            "It's also stuck on the third floor": observation(
                intent=None, issue_description=updated, review_decision="change",
                safety_recheck_required=recommendation,
                safety_recheck_evidence=(
                    "It's also stuck on the third floor" if recommendation is not None else None
                ),
            ),
            "Yes please": observation(
                intent=None, issue_description=None, sms_decision="accept",
            ),
        })
        self.intake_backend(backend, ())
        backend.create_order.return_value = CreatedOrder("13452600", "OPEN")
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(runtime, SAFETY_QUESTION, 1000)
            self.native_fragment(runtime, "Nobody is in danger", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            await self.ask(runtime, issue_review_prompt(original), 2000)
            self.native_fragment(runtime, "It's also stuck on the third floor", 2200)
            await self.native_delegate(runtime, "native-3", offset=2300)
            await self.ask(runtime, recheck, 3000)
            snapshot = runtime.workflow.snapshot
            self.assertEqual(snapshot.intake.description, updated)
            self.assertEqual(snapshot.intake.issue_revision, 2)
            self.assertFalse(snapshot.intake.safety_cleared)
            self.assertFalse(snapshot.intake.approved)
            self.assertNotIn("complete issue again", self.drained_content())
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "Nobody is in danger", 3200)
            await self.native_delegate(runtime, "native-4", offset=3300)
            await self.ask(runtime, issue_review_prompt(updated, revised=True), 4000)
            self.assertTrue(runtime.workflow.snapshot.intake.safety_cleared)
            self.assertEqual(backend.set_issue.await_count, 2)
            self.assertEqual(backend.set_issue.call_args.args[2], updated)
            self.assertEqual(backend.duplicate_snapshot.await_count, 2)
            backend.create_order.assert_not_awaited()
            # The read-back already asked about texts, so its answer completes the order.
            self.native_fragment(runtime, "Yes please", 4200)
            await self.native_delegate(runtime, "native-5", offset=4300)
            await self.next_native_event(
                lambda event: "work order was created" in event.get("content", "")
            )
            backend.review.assert_awaited_once()
            backend.create_order.assert_awaited_once()
            self.assertEqual(runtime.workflow.snapshot.intake.issue_revision, 2)
        finally:
            await self.stop(runtime, task)

    async def test_native_change_without_issue_details_still_requests_clarification(self):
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
            "No, change it": observation(
                intent=None, issue_description=None, review_decision="change",
            ),
            "Motor and door are broken": observation(
                intent=None, issue_description="Motor and door are broken",
                review_decision="change",
            ),
        })
        self.intake_backend(backend, ())
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(runtime, SAFETY_QUESTION, 1000)
            self.native_fragment(runtime, "Nobody is in danger", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            await self.ask(runtime, issue_review_prompt("Broken motor"), 2000)
            self.native_fragment(runtime, "No, change it", 2200)
            await self.native_delegate(runtime, "native-3", offset=2300)
            event = await self.next_native_event(
                lambda event: "complete issue again" in event.get("content", "")
            )
            self.assertEqual(runtime.workflow.snapshot.intake.description, "Broken motor")
            self.assertFalse(runtime.workflow.snapshot.intake.safety_cleared)
            backend.create_order.assert_not_awaited()
            runtime.feed_output({
                "type": "session.thinking.appended",
                "client_event_id": event["event_id"], "end_ms": 2900,
            })
            self.native_fragment(runtime, "Tell me the whole problem once more?", 3000,
                                 caller=False)
            self.native_fragment(runtime, "Motor and door are broken", 3200)
            await self.native_delegate(runtime, "native-4", offset=3300)
            async with asyncio.timeout(1):
                while (
                    runtime.workflow.snapshot.intake.description != "Motor and door are broken"
                ):
                    await asyncio.sleep(0.01)
        finally:
            await self.stop(runtime, task)

    async def test_false_duplicate_for_different_fault_continues_through_creation_gates(self):
        description = "Elevator doors stuck open"
        text = "New issue at 100 Oak Street: elevator doors stuck open"
        order = OpenOrder("OP-1", "Elevator light broken", "OPEN")
        runtime, client, backend = self.native_runtime({
            text: observation(
                issue_description=description,
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            "Nobody is in danger": observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="Nobody is in danger", duplicate_order_ids=["OP-1"],
            ),
            "That's correct": observation(
                intent=None, issue_description=None, review_decision="approve",
            ),
            "No thanks": observation(
                intent=None, issue_description=None, sms_decision="decline",
            ),
        })
        self.intake_backend(backend, (order,))
        client.verify_duplicates.side_effect = [
            (comparison(description, order),),
            (comparison(description, order, "different_issue"),),
        ]
        order_id = "DEMO-" + backend.open.return_value.context_id + "-1"
        backend.create_order.return_value = CreatedOrder(order_id, "OPEN")
        backend.close.return_value = order_id
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(runtime, SAFETY_QUESTION, 1000)
            self.native_fragment(runtime, "Nobody is in danger", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            await self.ask(runtime, issue_review_prompt(description), 2000)
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "That's correct", 2200)
            await self.native_delegate(runtime, "native-3", offset=2300)
            await self.ask(runtime, TEXT_UPDATES_QUESTION, 3000)
            backend.create_order.assert_not_awaited()
            self.native_fragment(runtime, "No thanks", 3200)
            await self.native_delegate(runtime, "native-4", offset=3300)
            await self.next_native_event(
                lambda event: "work order was created" in event.get("content", "")
            )
            self.assertEqual(client.verify_duplicates.await_count, 2)
            backend.review.assert_awaited_once()
            backend.text_choice.assert_awaited_once()
            backend.create_order.assert_awaited_once()
        finally:
            await self.stop(runtime, task)

    async def test_uncertain_duplicate_asks_targeted_question_without_claiming_match(self):
        await self.check_uncertain_duplicate(("same_issue",), ("uncertain",))

    async def test_primary_uncertainty_does_not_request_independent_verification(self):
        await self.check_uncertain_duplicate(("uncertain",), ())

    async def test_verified_difference_does_not_clear_another_uncertain_order(self):
        await self.check_uncertain_duplicate(
            ("same_issue", "uncertain"), ("different_issue",),
        )

    async def check_uncertain_duplicate(self, primary_decisions, verification_decisions):
        description = "Elevator doors stuck open"
        text = "New issue at 100 Oak Street: elevator doors stuck open"
        orders = tuple(
            OpenOrder(f"OP-{index}", f"Elevator problem {index}", "OPEN")
            for index in range(1, len(primary_decisions) + 1)
        )
        runtime, client, backend = self.native_runtime({
            text: observation(
                issue_description=description,
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            "Nobody is in danger": observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="Nobody is in danger",
            ),
        })
        self.intake_backend(backend, orders)
        client.verify_duplicates.side_effect = [
            tuple(
                comparison(description, order, decision)
                for order, decision in zip(orders, decisions, strict=False)
            )
            for decisions in (primary_decisions, verification_decisions) if decisions
        ]
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(runtime, SAFETY_QUESTION, 1000)
            self.native_fragment(runtime, "Nobody is in danger", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            event = await self.next_native_event(
                lambda event: "targeted question" in event.get("content", "")
            )
            self.assertIn(description, event["content"])
            self.assertIn(orders[-1].description, event["content"])
            self.assertNotIn("already covers", event["content"])
            self.assertEqual(
                [args.args for args in client.verify_duplicates.await_args_list],
                [(description, orders)] + (
                    [(description, orders[:len(verification_decisions)])]
                    if verification_decisions else []
                ),
            )
            backend.create_order.assert_not_awaited()
            self.assertEqual(runtime.workflow.snapshot.intake.duplicate, DuplicateResult.UNKNOWN)
        finally:
            await self.stop(runtime, task)

    async def test_duplicate_verification_cannot_survive_an_issue_change(self):
        text = "New issue at 100 Oak Street: broken motor"
        order = OpenOrder("OP-1", "Broken motor", "OPEN")
        runtime, client, backend = self.native_runtime({
            text: observation(
                issue_description="Broken motor",
                **address_facts(street_number="100", street_name="Oak Street"),
            ),
            "Nobody is in danger": observation(
                intent=None, issue_description=None, safety="no_danger",
                safety_evidence="Nobody is in danger", duplicate_order_ids=["OP-1"],
            ),
        })
        self.intake_backend(backend, (order,))
        entered, release = asyncio.Event(), asyncio.Event()

        async def verify(description, orders):
            entered.set()
            await release.wait()
            return (comparison(description, orders[0]),)

        client.verify_duplicates.side_effect = verify
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(runtime, SAFETY_QUESTION, 1000)
            self.native_fragment(runtime, "Nobody is in danger", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            await asyncio.wait_for(entered.wait(), 1)
            async with asyncio.timeout(1):
                while not backend.duplicate_snapshot.await_count:
                    await asyncio.sleep(0.01)
            await runtime.workflow.set_issue_description(
                runtime.workflow.snapshot.revision, "Doors stuck closed",
            )
            release.set()
            await self.next_native_event(
                lambda event: SAFETY_RECHECK_QUESTION in event.get("content", "")
            )
            backend.duplicate_result.assert_not_awaited()
            backend.create_order.assert_not_awaited()
        finally:
            release.set()
            await self.stop(runtime, task)

    async def test_duplicate_verifier_failure_does_not_record_clearance_or_create(self):
        text = "New issue at 100 Oak Street: broken motor"
        runtime, client, backend = self.native_runtime({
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
        client.verify_duplicates.side_effect = CallObserverError("verification unavailable")
        task = asyncio.create_task(runtime.run())
        try:
            self.native_fragment(runtime, text, 0)
            await self.native_delegate(runtime)
            await self.ask(runtime, SAFETY_QUESTION, 1000)
            self.native_fragment(runtime, "Nobody is in danger", 1200)
            await self.native_delegate(runtime, "native-2", offset=1300)
            await self.next_native_event(
                lambda event: "work-order service is temporarily unavailable"
                in event.get("content", "")
            )
            # The failed early comparison gets one fresh attempt.
            self.assertEqual(client.verify_duplicates.await_count, 2)
            backend.duplicate_result.assert_not_awaited()
            backend.create_order.assert_not_awaited()
        finally:
            await self.stop(runtime, task)

    async def test_early_duplicate_comparison_is_reused_only_for_the_same_orders(self):
        text = "New issue at 100 Oak Street: broken motor"
        light = OpenOrder("OP-1", "Broken light", "OPEN")
        scenarios = (((light,), 1), ((light, OpenOrder("OP-2", "Noisy door", "OPEN")), 2))
        for orders, comparisons in scenarios:
            with self.subTest(orders=len(orders)):
                self.events = asyncio.Queue()
                runtime, client, backend = self.native_runtime({
                    text: observation(
                        issue_description="Broken motor",
                        **address_facts(street_number="100", street_name="Oak Street"),
                    ),
                    "Nobody is in danger": observation(
                        intent=None, issue_description=None, safety="no_danger",
                        safety_evidence="Nobody is in danger",
                    ),
                })
                self.intake_backend(backend, orders)
                backend.open_orders.return_value = (light,)
                task = asyncio.create_task(runtime.run())
                try:
                    self.native_fragment(runtime, text, 0)
                    await self.native_delegate(runtime)
                    await self.ask(runtime, SAFETY_QUESTION, 1000)
                    async with asyncio.timeout(1):
                        while not client.verify_duplicates.await_count:
                            await asyncio.sleep(0.01)
                    backend.duplicate_snapshot.assert_not_awaited()
                    self.native_fragment(runtime, "Nobody is in danger", 1200)
                    await self.native_delegate(runtime, "native-2", offset=1300)
                    await self.ask(runtime, issue_review_prompt("Broken motor"), 2000)
                    self.assertEqual(client.verify_duplicates.await_count, comparisons)
                finally:
                    await self.stop(runtime, task)

    async def test_native_non_material_issue_updates_preserve_observed_safety_clearance(self):
        scenarios = (
            ("Elevator lights flickering", "The lights don't come on",
             "Elevator lights do not come on"),
            ("Elevator moving slowly", "It's also making noise",
             "Elevator moving slowly and making noise"),
        )
        for original, update, revised in scenarios:
            with self.subTest(update=update):
                text = f"New issue at 100 Oak Street: {original}"
                runtime, _, backend = self.native_runtime({
                    text: observation(
                        issue_description=original,
                        **address_facts(street_number="100", street_name="Oak Street"),
                    ),
                    "Nobody is in danger": observation(
                        intent=None, issue_description=None, safety="no_danger",
                        safety_evidence="Nobody is in danger", duplicate_order_ids=[],
                    ),
                    update: observation(
                        intent=None, issue_description=revised, review_decision="change",
                        safety_recheck_required=False, safety_recheck_evidence=update,
                        duplicate_order_ids=[],
                    ),
                    "No text updates": observation(
                        intent=None, issue_description=None, sms_decision="decline",
                    ),
                })
                self.intake_backend(backend, ())
                backend.create_order.return_value = CreatedOrder("13452600", "OPEN")
                task = asyncio.create_task(runtime.run())
                try:
                    self.native_fragment(runtime, text, 0)
                    await self.native_delegate(runtime)
                    await self.ask(runtime, SAFETY_QUESTION, 1000)
                    self.native_fragment(runtime, "Nobody is in danger", 1200)
                    await self.native_delegate(runtime, "native-2", offset=1300)
                    # GPT-Live rewords the first read-back, so it is never matched.
                    await self.ask(
                        runtime, issue_review_prompt(original), 2000,
                        spoken_text=f"I have the issue as {original}. Would you like a change?",
                    )
                    before = runtime.workflow.snapshot.intake
                    self.assertIsNone(before.review_sequence)
                    self.native_fragment(runtime, update, 2200)
                    await self.native_delegate(runtime, "native-3", offset=2300)
                    event = await self.next_native_event(
                        lambda event, revised=revised: event.get("type") == "session.commentary.append"
                        or issue_review_prompt(revised, revised=True) in event.get("content", "")
                    )
                    readback = issue_review_prompt(revised, revised=True)
                    self.assertIn(readback, event["content"])
                    runtime.feed_output({
                        "type": "session.thinking.appended",
                        "client_event_id": event["event_id"], "end_ms": 2900,
                    })
                    self.native_fragment(runtime, readback, 3000, caller=False)
                    await asyncio.sleep(0.01)
                    backend.create_order.assert_not_awaited()
                    self.native_fragment(runtime, "No text updates", 3200)
                    await self.native_delegate(runtime, "native-4", offset=3300)
                    await self.next_native_event(
                        lambda event: "work order was created" in event.get("content", "")
                    )
                    after = runtime.workflow.snapshot.intake
                    self.assertEqual(after.description, revised)
                    self.assertEqual(after.issue_revision, 2)
                    self.assertTrue(after.safety_cleared)
                    self.assertEqual(after.safety_question_sequence, before.safety_question_sequence)
                    self.assertEqual(after.safety_answer_sequence, before.safety_answer_sequence)
                    self.assertEqual(
                        backend.safety_event.call_args_list[-2].kwargs["sequence"],
                        before.safety_question_sequence,
                    )
                    self.assertEqual(
                        backend.safety_event.call_args_list[-1].kwargs["sequence"],
                        before.safety_answer_sequence,
                    )
                    self.assertTrue(after.approved)
                    self.assertEqual(backend.duplicate_snapshot.await_count, 2)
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
