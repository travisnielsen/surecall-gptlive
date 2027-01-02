import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx2
from azure.ai.projects.aio import AIProjectClient
from azure.ai.projects.models import AgentVersionDetails, PromptAgentDefinition, Reasoning
from openai.lib._pydantic import to_strict_json_schema
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from gateway.call_context import CustomerAddress, OpenOrder
from gateway.call_observer import (
    CallObserver,
    CallObserverError,
    CallObserverFailureReason,
    DuplicateComparison,
    ObservationBatch,
    ObservationInput,
    WorkflowContext,
    project_call_observer,
)
from gateway.telemetry import GatewayTelemetry
from gateway.transcript import ConversationEntry
from tests.support import SyntheticCredential, response_with_content


def observation(**changes):
    return {
        "intent": "new_issue",
        "street_number": [],
        "street_name": [],
        "city": [],
        "issue_description": "Broken light",
        "safety": "unknown",
        "safety_evidence": None,
        "review_decision": None,
        "sms_decision": None,
        "order_selection": None,
        "close_decision": None,
        "topic": "relevant",
        "consecutive_off_topic_turns": 0,
        **changes,
    }


def with_caller(source):
    return replace(source, conversation=(ConversationEntry(
        "caller", source.turn_id, source.transcript_event_ids, source.utterance,
        source.generation, source.workflow_revision, source.issue_revision, 0, 100,
    ),))


def result(content, status="completed"):
    return httpx2.Response(200, json=response_with_content(content, status))


def text_result(fields):
    fields = {"observations": [
        {"turn_id": "turn-1", "question_event_ids": [], "close_basis": None,
         "close_evidence": None, **fields},
    ]}
    return result([{"type": "output_text", "text": json.dumps(fields), "annotations": []}])


def comparison(description, order, decision="same_issue"):
    return DuplicateComparison(
        order_id=order.order_id, decision=decision,
        reason="Both descriptions report the same fault." if decision == "same_issue"
        else "The reported fault details differ or are insufficient.",
    )


def question_assessment(kind, *, complete=True, safety_coverage=None):
    return {
        "kind": kind, "complete": complete,
        "safety_coverage": safety_coverage if safety_coverage is not None else (
            ["entrapment", "injury", "immediate_danger"] if kind == "safety" else []
        ),
    }


@asynccontextmanager
async def interpreter(handler, **kwargs):
    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http,
        AIProjectClient(
            endpoint="https://example.services.ai.azure.com/api/projects/demo",
            credential=SyntheticCredential(),
        ) as project,
        project.get_openai_client(http_client=http, max_retries=0) as client,
    ):
        yield CallObserver(client, agent_name="policy", agent_version="6", **kwargs)


class GatewayCallObserverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.source = with_caller(ObservationInput(
            call_id="call-1",
            turn_id="turn-1",
            transcript_event_ids=("event-1", "event-2"),
            generation=1,
            workflow_revision=3,
            issue_revision=2,
            utterance="The light is broken. Nobody is trapped or hurt.",
        ))

    async def test_semantic_safety_question_accepts_variations_and_fragmented_speech(self):
        for fragments in (
            ("Before we continue with this elevator, is anyone trapped, hurt, or in danger?",),
            ("Can everyone get out safely? Is anybody injured or facing an immediate risk?",),
            ("Is anyone unable to leave? ", "Any injuries or immediate danger?"),
        ):
            with self.subTest(fragments=fragments):
                questions = tuple(
                    ConversationEntry(
                        "assistant", f"q-{index}", (f"q-{index}",), text,
                        1, 3, 2, index * 20, index * 20 + 10,
                    )
                    for index, text in enumerate(fragments)
                )
                reply = ConversationEntry(
                    "caller", "reply", self.source.transcript_event_ids, "No", 1, 3, 2, 100, 110,
                )
                source = replace(
                    self.source, utterance=reply.text, conversation=(*questions, reply),
                    expected_answer=None,
                )
                fields = observation(
                    intent=None, issue_description=None, safety="no_danger",
                    safety_evidence="No", question_assessment=question_assessment("safety"),
                    question_event_ids=[entry.event_ids[0] for entry in questions],
                    answer_event_ids=list(reply.event_ids),
                )
                async with interpreter(lambda _, fields=fields: text_result(fields)) as client:
                    observed = await client.interpret(source)
                self.assertEqual(observed.observation.safety, "no_danger")
                self.assertEqual(observed.question_end_ms, questions[-1].end_ms)
                self.assertEqual(observed.answer_start_ms, 100)

    async def test_partial_safety_or_wrong_question_kind_does_not_authorize_an_answer(self):
        question = ConversationEntry(
            "assistant", "q", ("question",), "Can everyone get out?", 1, 3, 2, 0, 50,
        )
        reply = ConversationEntry(
            "caller", "reply", self.source.transcript_event_ids, "No; the doors are stuck open.",
            1, 3, 2, 100, 110,
        )
        source = replace(self.source, utterance=reply.text, conversation=(question, reply))
        for assessment in (
            question_assessment("safety", safety_coverage=["entrapment"]),
            question_assessment("safety", complete=False),
            question_assessment("sms"),
            {"kind": "invented"},
        ):
            with self.subTest(assessment=assessment):
                fields = observation(
                    intent=None, issue_description="Doors stuck open", safety="no_danger",
                    safety_evidence="No", question_assessment=assessment,
                    question_event_ids=["question"], answer_event_ids=list(reply.event_ids),
                )
                async with interpreter(lambda _, fields=fields: text_result(fields)) as client:
                    observed = await client.interpret(source)
                self.assertEqual(observed.observation.issue_description, "Doors stuck open")
                self.assertEqual(observed.observation.safety, "unknown")

    async def test_question_assessment_cannot_use_stale_or_late_speech(self):
        question = ConversationEntry(
            "assistant", "q", ("question",), "Any entrapment, injury or immediate risk?",
            1, 3, 2, 0, 50,
        )
        reply = ConversationEntry(
            "caller", "reply", self.source.transcript_event_ids, "No", 1, 3, 2, 100, 110,
        )
        for changed in (
            replace(question, generation=0), replace(question, issue_revision=1),
            replace(question, end_ms=100), replace(question, workflow_revision=1),
        ):
            with self.subTest(question=changed):
                source = replace(
                    self.source, utterance=reply.text, conversation=(changed, reply),
                    request_revision=2,
                )
                fields = observation(
                    intent=None, issue_description=None, safety="no_danger",
                    safety_evidence="No", question_assessment=question_assessment("safety"),
                    question_event_ids=["question"], answer_event_ids=list(reply.event_ids),
                )
                async with interpreter(lambda _, fields=fields: text_result(fields)) as client:
                    with self.assertRaises(CallObserverError):
                        await client.interpret(source)

    async def test_bad_question_provenance_preserves_issue_update_but_not_clearance(self):
        question = ConversationEntry(
            "assistant", "q", ("question",), "Anyone trapped, injured or in danger?",
            1, 3, 2, 0, 50,
        )
        reply = ConversationEntry(
            "caller", "reply", self.source.transcript_event_ids, "No; the doors are stuck open.",
            1, 3, 2, 100, 110,
        )
        source = replace(self.source, utterance=reply.text, conversation=(question, reply))
        fields = observation(
            intent=None, issue_description="Doors stuck open", safety="no_danger",
            safety_evidence="No", question_assessment=question_assessment("safety"),
            question_event_ids=["invented"], answer_event_ids=list(reply.event_ids),
        )
        async with interpreter(lambda _: text_result(fields)) as client:
            with self.assertLogs("gateway.call_observer", "WARNING"):
                observed = await client.interpret(source)
        self.assertEqual(observed.observation.issue_description, "Doors stuck open")
        self.assertEqual(observed.observation.safety, "unknown")
        self.assertIsNone(observed.observation.question_assessment)
        self.assertEqual(observed.question_event_ids, ())

    async def test_duplicate_verification_is_focused_and_independent(self):
        description = "Elevator doors stuck open"
        orders = (OpenOrder("OP-1", "Elevator light broken", "OPEN"),)
        different = comparison(description, orders[0], "different_issue")
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            return result([{
                "type": "output_text", "text": json.dumps({
                    "comparisons": [different.model_dump()],
                }), "annotations": [],
            }])

        async with interpreter(handler, model="observer-model") as client:
            self.assertEqual(await client.verify_duplicates(description, orders), (different,))
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request["model"], "observer-model")
        self.assertFalse(request["store"])
        self.assertNotIn("agent_reference", request)
        self.assertEqual(json.loads(request["input"]), {
            "reported_issue": description,
            "orders": [{"order_id": "OP-1", "description": "Elevator light broken"}],
        })
        self.assertTrue(request["text"]["format"]["strict"])

    async def test_duplicate_verifier_rejects_unavailable_or_ungrounded_results(self):
        orders = (OpenOrder("OP-1", "Broken light", "OPEN"),)
        item = comparison("Broken light", orders[0]).model_dump()
        bad_results = (
            {"comparisons": []},
            {"comparisons": [item, item]},
            {"comparisons": [{**item, "order_id": "unknown"}]},
            {"comparisons": [{**item, "reason": " "}]},
            {"comparisons": [{**item, "decision": "invalid"}]},
        )
        for fields in bad_results:
            with self.subTest(fields=fields):
                async with interpreter(lambda _, fields=fields: result([{
                    "type": "output_text", "text": json.dumps(fields), "annotations": [],
                }]), model="observer-model") as client:
                    with self.assertLogs("gateway.call_observer", "WARNING"):
                        with self.assertRaises(CallObserverError):
                            await client.verify_duplicates("Broken light", orders)
        async with interpreter(lambda _: None) as client:
            with self.assertRaises(CallObserverError):
                await client.verify_duplicates("Broken light", orders)
        async with interpreter(
            lambda _: httpx2.Response(503, json={"error": {"message": "unavailable"}}),
            model="observer-model",
        ) as client:
            with self.assertLogs("gateway.call_observer", "WARNING"):
                with self.assertRaises(CallObserverError):
                    await client.verify_duplicates("Broken light", orders)

    async def test_duplicate_verifier_rejects_incomplete_json_and_timeout(self):
        orders = (OpenOrder("OP-1", "Broken light", "OPEN"),)
        for response in (
            result([], status="incomplete"),
            result([{"type": "output_text", "text": "not json", "annotations": []}]),
        ):
            with self.subTest(response=response):
                async with interpreter(
                    lambda _, response=response: response, model="observer-model",
                ) as client:
                    with self.assertLogs("gateway.call_observer", "WARNING"):
                        with self.assertRaises(CallObserverError):
                            await client.verify_duplicates("Broken light", orders)

        async def slow_response(_):
            await asyncio.sleep(1)
            return result([])

        async with interpreter(
            slow_response, model="observer-model", timeout=0.01,
        ) as client:
            with self.assertLogs("gateway.call_observer", "WARNING"):
                with self.assertRaises(CallObserverError):
                    await client.verify_duplicates("Broken light", orders)

    async def test_warm_up_uses_the_pinned_agent_and_tolerates_service_failure(self):
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            return httpx2.Response(503, json={"error": {"message": "unavailable"}})

        async with interpreter(handler) as client:
            with self.assertLogs("gateway.call_observer", "WARNING"):
                await client.warm_up()
        self.assertEqual(requests[0]["agent_reference"]["name"], "policy")
        self.assertFalse(requests[0]["store"])
        self.assertEqual(json.loads(requests[0]["input"])["fresh_episodes"], [])

    async def test_farewell_check_asks_the_observer_model_and_tolerates_failure(self):
        requests = []
        responses = [
            result([{
                "type": "output_text", "text": '{"said_goodbye": true}', "annotations": [],
            }]),
            httpx2.Response(503, json={"error": {"message": "unavailable"}}),
        ]

        def handler(request):
            requests.append(json.loads(request.content))
            return responses.pop(0)

        turns = (("assistant", "Tot ziens!"),)
        async with interpreter(handler) as client:
            self.assertFalse(await client.said_goodbye(turns))
        async with interpreter(handler, model="observer-model") as client:
            self.assertTrue(await client.said_goodbye(turns))
            with self.assertLogs("gateway.call_observer", "WARNING"):
                self.assertFalse(await client.said_goodbye(turns))
        self.assertEqual(requests[0]["model"], "observer-model")
        self.assertNotIn("agent_reference", requests[0])

    async def test_native_request_compares_private_address_in_one_inference(self):
        text = "Status at one hundred Oak St"
        source = replace(
            self.source, utterance=text,
            reference_address=CustomerAddress("100", "Oak Street", "Chicago"),
            workflow_context=WorkflowContext("status", False, False, False, False),
            conversation=(ConversationEntry(
                "caller", "native-stream", self.source.transcript_event_ids,
                text, 1, 3, 2, 0, 100,
            ),),
        )
        requests = []

        def handler(request):
            body = json.loads(request.content)
            payload = json.loads(body["input"])
            requests.append(payload)
            self.assertEqual(len(payload["fresh_episodes"]), 1)
            self.assertEqual(payload["conversation"][0]["text"], text)
            self.assertEqual(payload["private_reference_address"], {
                "street_number": "100", "street_name": "Oak Street", "city": "Chicago",
            })
            self.assertEqual(payload["workflow_context"], {
                "phase": "status", "address_verified": False, "safety_cleared": False,
                "issue_approved": False, "text_updates_decided": False,
                "pending_operation": None, "last_completed_operation": None,
            })
            return text_result(observation(
                intent="status", issue_description=None, consecutive_off_topic_turns=0,
                street_number=[{"state": "provided", "value": "one hundred",
                                "evidence": "one hundred", "match": "matched"}],
                street_name=[{"state": "provided", "value": "Oak St",
                              "evidence": "Oak St", "match": "matched"}],
            ))

        async with interpreter(handler) as client:
            observed = await client.interpret(source)
        self.assertEqual(len(requests), 1)
        self.assertEqual(observed.observation.street_number[0].value, "100")
        self.assertEqual(observed.observation.street_name[0].value, "Oak Street")
        self.assertEqual(observed.observation.city, [])

    async def test_native_answer_cites_actual_reply_not_an_inferred_packet_start(self):
        source = replace(
            self.source, utterance="Thanks.No thanks",
            conversation=(
                ConversationEntry("caller", "earlier", ("event-1",), "Thanks.", 1, 3, 2, 0, 20),
                ConversationEntry("assistant", "q", ("question",), "Anything else?",
                                  1, 3, 2, 50, 90),
                ConversationEntry("caller", "reply", ("event-2",), "No thanks", 1, 3, 2, 120, 130),
            ),
        )
        for answer_ids, valid in ((["event-2"], True), (["event-1"], False)):
            with self.subTest(answer_ids=answer_ids):
                fields = observation(
                    intent=None, issue_description=None, close_decision="finish",
                    consecutive_off_topic_turns=0, question_event_ids=["question"],
                    close_basis="question", close_evidence="No thanks",
                    answer_event_ids=answer_ids,
                )
                async with interpreter(lambda _, fields=fields: text_result(fields)) as client:
                    if valid:
                        result = await client.interpret(source)
                        self.assertEqual(result.answer_start_ms, 120)
                        self.assertEqual(result.question_end_ms, 90)
                    else:
                        with self.assertRaises(CallObserverError):
                            await client.interpret(source)

    async def test_model_sees_one_short_id_per_entry_and_citations_are_restored(self):
        question = ConversationEntry(
            "assistant", "q", ("question-1", "question-2"), "Anything else?", 1, 3, 2, 0, 50,
        )
        reply = ConversationEntry(
            "caller", "reply", self.source.transcript_event_ids, "No thanks", 1, 3, 2, 100, 150,
        )
        source = replace(
            self.source, utterance=reply.text, conversation=(question, reply),
        )
        requests = []

        def handler(request):
            requests.append(json.loads(json.loads(request.content)["input"]))
            return text_result(observation(
                intent=None, issue_description=None, close_decision="finish",
                consecutive_off_topic_turns=0, question_event_ids=["e1"],
                close_basis="question", close_evidence="No thanks", answer_event_ids=["e2"],
            ))

        async with interpreter(handler) as client:
            result = await client.interpret(source)
        self.assertEqual(
            [entry["event_ids"] for entry in requests[0]["conversation"]], [["e1"], ["e2"]],
        )
        self.assertEqual(requests[0]["fresh_episodes"][0]["event_ids"], ["e2"])
        self.assertEqual(result.question_event_ids, ("question-1",))
        self.assertEqual(result.answer_start_ms, 100)

    async def test_close_ignores_replayed_address_and_wrapped_quote_but_not_invented_evidence(self):
        earlier = ConversationEntry(
            "caller", "earlier", ("earlier-1",), "I'm at 100 Oak Street", 1, 3, 2, 0, 50,
        )
        reply = ConversationEntry(
            "caller", "reply", self.source.transcript_event_ids, "No, I'm done", 1, 3, 2, 100, 150,
        )
        source = replace(
            self.source, utterance=reply.text, conversation=(earlier, reply),
        )

        def close(address_evidence):
            return text_result(observation(
                intent=None, issue_description=None, close_decision="finish",
                consecutive_off_topic_turns=0, question_event_ids=[],
                close_basis="explicit", close_evidence="\u201cI'm done\u201d",
                answer_event_ids=["e2"],
                city=[], street_name=[], street_number=[
                    {"value": "100", "state": "provided", "match": "matched",
                     "evidence": address_evidence},
                ],
            ))

        async with interpreter(lambda request: close('"100 Oak Street"')) as client:
            result = await client.interpret(source)
        self.assertEqual(result.observation.close_decision, "finish")
        self.assertEqual(result.observation.street_number, [])
        async with interpreter(lambda request: close("100 Elm Street")) as client:
            with self.assertRaises(CallObserverError):
                await client.interpret(source)

    async def test_native_close_accepts_partial_question_citations_but_preserves_provenance(self):
        question = ConversationEntry(
            "assistant", "status-and-question", tuple(f"question-{i}" for i in range(31)),
            "Your order is received. Is there anything else I can help you with?",
            1, 3, 2, 25600, 39000,
        )
        reply = ConversationEntry(
            "caller", "reply", self.source.transcript_event_ids, "No, thank you",
            1, 3, 2, 42200, 43200,
        )
        fields = observation(
            intent=None, issue_description=None, close_decision="finish",
            consecutive_off_topic_turns=0, question_event_ids=["question-29", "question-30"],
            close_basis="question", close_evidence=reply.text,
            answer_event_ids=list(reply.event_ids),
        )
        cases = (
            (question, fields["question_event_ids"], True),
            (question, ["question-29", "invented"], False),
            (question, ["question-29", "question-29"], False),
            (question, ["event-1"], False),
            (replace(question, generation=0), fields["question_event_ids"], False),
            (replace(question, issue_revision=1), fields["question_event_ids"], False),
            (replace(question, workflow_revision=2), fields["question_event_ids"], False),
            (replace(question, end_ms=42200), fields["question_event_ids"], False),
        )
        for entry, citations, valid in cases:
            with self.subTest(entry=entry, citations=citations):
                source = replace(
                    self.source, utterance=reply.text,
                    request_revision=3, conversation=(entry, reply),
                )
                async with interpreter(lambda _, citations=citations: text_result({
                    **fields, "question_event_ids": citations,
                })) as client:
                    if valid:
                        result = await client.interpret(source)
                        self.assertEqual(result.observation.close_decision, "finish")
                        self.assertEqual(result.question_end_ms, 39000)
                        self.assertEqual(result.answer_start_ms, 42200)
                    else:
                        with self.assertRaises(CallObserverError) as error:
                            await client.interpret(source)
                        self.assertEqual(
                            error.exception.reason, CallObserverFailureReason.QUESTION_PROVENANCE,
                        )

    async def test_close_survives_an_unsupported_safety_clearance(self):
        # The observer echoed the earlier safety answer on the caller's closing turn.
        reply = ConversationEntry(
            "caller", "reply", self.source.transcript_event_ids, "That was it. Thanks.",
            1, 3, 2, 100, 150,
        )
        source = replace(
            self.source, utterance=reply.text, expected_answer="close", conversation=(reply,),
        )
        for evidence in (None, "No."):
            with self.subTest(evidence=evidence):
                fields = observation(
                    intent=None, issue_description=None, close_decision="finish",
                    consecutive_off_topic_turns=0, question_event_ids=[],
                    close_basis="explicit", close_evidence=reply.text,
                    answer_event_ids=list(reply.event_ids),
                    safety="no_danger", safety_evidence=evidence,
                )
                async with interpreter(lambda _, fields=fields: text_result(fields)) as client:
                    result = await client.interpret(source)
                self.assertEqual(result.observation.close_decision, "finish")
                self.assertEqual(result.observation.safety, "unknown")

    async def test_closing_quote_allows_punctuation_spacing_without_changing_words(self):
        for text, valid in (
            (" No , thank you", True),
            ("No,\nthank you", True),
            ("Yes, thank you", False),
            ("No, thankyou", False),
            ("No one, thank you", False),
        ):
            with self.subTest(text=text):
                source = replace(
                    self.source, utterance=text,
                    conversation=(
                        ConversationEntry(
                            "assistant", "question", ("question",),
                            "Is there anything else I can help you with?", 1, 3, 2, 0, 100,
                        ),
                        ConversationEntry(
                            "caller", "reply", self.source.transcript_event_ids, text,
                            1, 3, 2, 200, 300,
                        ),
                    ),
                )
                fields = observation(
                    intent=None, issue_description=None, close_decision="finish",
                    consecutive_off_topic_turns=0, question_event_ids=["question"],
                    close_basis="question", close_evidence="No, thank you",
                    answer_event_ids=list(source.transcript_event_ids),
                )
                async with interpreter(lambda _, fields=fields: text_result(fields)) as client:
                    if valid:
                        result = await client.interpret(source)
                        self.assertEqual(result.observation.close_decision, "finish")
                    else:
                        with self.assertRaises(CallObserverError) as error:
                            await client.interpret(source)
                        self.assertEqual(
                            error.exception.reason, CallObserverFailureReason.CLOSING_PROVENANCE,
                        )

    async def test_close_context_does_not_replace_missing_question_citations(self):
        source = replace(
            self.source, utterance="No, thank you", expected_answer="close",
            checkpoint="close",
            workflow_context=WorkflowContext(
                "call_close", True, False, False, False,
                last_completed_operation="status_result_supplied",
            ),
            conversation=(
                ConversationEntry(
                    "assistant", "question", ("question",), "Anything else?",
                    1, 3, 2, 0, 100,
                ),
                ConversationEntry(
                    "caller", "reply", self.source.transcript_event_ids, "No, thank you",
                    1, 3, 2, 200, 300,
                ),
            ),
        )
        fields = observation(
            intent=None, issue_description=None, close_decision="finish",
            consecutive_off_topic_turns=0, question_event_ids=[],
            answer_event_ids=list(source.transcript_event_ids),
            close_basis="question", close_evidence=source.utterance,
        )
        async with interpreter(lambda _: text_result(fields)) as client:
            with self.assertRaises(CallObserverError) as error:
                await client.interpret(source)
        self.assertEqual(error.exception.reason, CallObserverFailureReason.CLOSING_PROVENANCE)

    async def test_question_rejection_logs_timing_boundaries_without_speech(self):
        source = replace(
            self.source, utterance="Private caller words", transcript_event_ids=("event-1",),
            conversation=(
                ConversationEntry(
                    "assistant", "q", ("question",), "Private question words", 1, 3, 2, 0, 100,
                ),
                ConversationEntry(
                    "caller", "turn-1", ("event-1",), "Private caller words", 1, 3, 2, 100, 150,
                ),
            ),
        )
        payload = {"observations": [{
            **observation(intent=None, issue_description=None),
            "turn_id": "turn-1", "question_event_ids": ["question"],
            "close_basis": None, "close_evidence": None, "answer_event_ids": ["event-1"],
        }]}
        async with interpreter(lambda request: result([
            {"type": "output_text", "text": json.dumps(payload), "annotations": []},
        ])) as client:
            with (
                self.assertLogs("gateway.call_observer", level="DEBUG") as logs,
                self.assertRaises(CallObserverError) as error,
            ):
                await client.interpret(source)
        self.assertEqual(error.exception.reason, CallObserverFailureReason.QUESTION_PROVENANCE)
        logged = "\n".join(logs.output)
        self.assertIn("question_count=1 matched_question_ids=1", logged)
        self.assertIn("caller_start_ms=100 latest_question_end_ms=100", logged)
        self.assertNotIn("Private caller words", logged)
        self.assertNotIn("Private question words", logged)

    async def test_capacity_timeout_and_cancellation_record_no_model_request(self):
        for outcome in ("timeout", "cancelled"):
            with self.subTest(outcome=outcome):
                exporter = InMemorySpanExporter()
                provider = TracerProvider()
                provider.add_span_processor(SimpleSpanProcessor(exporter))
                telemetry = GatewayTelemetry(provider.get_tracer("test.gateway"))
                requests = []

                def handler(request, requests=requests):
                    requests.append(request)
                    return text_result(observation())

                try:
                    async with interpreter(
                        handler,
                        telemetry=telemetry,
                        max_concurrency=1,
                        timeout=0.01 if outcome == "timeout" else 30,
                    ) as client:
                        await client._semaphore.acquire()
                        task = asyncio.create_task(
                            client.interpret(replace(self.source, call_id="0123456789abcdef"))
                        )
                        try:
                            if outcome == "cancelled":
                                async with asyncio.timeout(1):
                                    while not client._semaphore._waiters:
                                        await asyncio.sleep(0)
                                task.cancel()
                                with self.assertRaises(asyncio.CancelledError):
                                    await task
                            else:
                                with self.assertRaisesRegex(CallObserverError, "timed out"):
                                    await task
                        finally:
                            client._semaphore.release()
                    span = exporter.get_finished_spans()[0]
                    self.assertEqual(requests, [])
                    self.assertEqual(
                        span.attributes.get("app.inference.request_started"), False
                    )
                    self.assertEqual(
                        span.attributes.get("app.inference.capacity_wait_outcome"), outcome
                    )
                    self.assertGreater(span.attributes["app.inference.capacity_wait_ms"], 0)
                    self.assertNotIn("app.inference.request_ms", span.attributes)
                finally:
                    provider.shutdown()

    async def test_failed_started_request_has_distinct_local_and_optional_span_attribution(self):
        for enabled in (False, True):
            with self.subTest(telemetry=enabled):
                exporter = InMemorySpanExporter()
                provider = TracerProvider()
                provider.add_span_processor(SimpleSpanProcessor(exporter))
                telemetry = (
                    GatewayTelemetry(provider.get_tracer("test.gateway")) if enabled else None
                )
                requests = []

                def handler(request, requests=requests):
                    requests.append(request)
                    return httpx2.Response(
                        429, json={"error": {"message": "synthetic limit", "type": "rate_limit"}}
                    )

                try:
                    with self.assertLogs("gateway.call_observer", level="DEBUG") as logs:
                        async with interpreter(handler, telemetry=telemetry) as client:
                            with self.assertRaisesRegex(
                                CallObserverError, "service request failed"
                            ):
                                await client.interpret(
                                    replace(self.source, call_id="0123456789abcdef")
                                )
                    self.assertEqual(len(requests), 1)
                    output = "\n".join(logs.output)
                    self.assertEqual(output.count("Call observer model request started:"), 1)
                    self.assertIn("outcome=acquired", output)
                    self.assertIn("request_started=True", output)
                    self.assertIn("request_ms=", output)
                    self.assertNotIn("request_ms=None", output)
                    self.assertNotIn(self.source.utterance, output)
                    spans = exporter.get_finished_spans()
                    if enabled:
                        self.assertEqual(len(spans), 1)
                        self.assertTrue(spans[0].attributes["app.inference.request_started"])
                        self.assertEqual(spans[0].attributes["app.outcome"], "error")
                        self.assertGreaterEqual(
                            spans[0].attributes["app.inference.request_ms"], 0
                        )
                    else:
                        self.assertEqual(spans, ())
                finally:
                    provider.shutdown()

    async def test_runtime_schema_matches_versioned_agent_definition(self):
        path = Path(__file__).resolve().parents[1] / "voice/call-observer-schema.json"
        self.assertEqual(json.loads(path.read_text()), to_strict_json_schema(ObservationBatch))

    def test_contextual_short_answer_rules_are_explicit(self):
        path = Path(__file__).resolve().parents[1] / "voice/call-observer.yaml"
        instructions = " ".join(path.read_text().split())
        for phrase in (
            "Read a short answer against the question actually asked",
            'asked whether to change anything, "No" approves and "Yes" means change',
            'Asked whether the summary is correct or right, "Yes" approves',
            "sms: agreeing to the offer means accept, refusing means decline",
            "clearly refuses further help",
        ):
            self.assertIn(phrase, instructions)

    async def test_checkpoint_is_context_not_caller_evidence(self):
        payloads = []

        def handler(request):
            payloads.append(json.loads(request.content))
            return text_result(observation(
                safety="no_danger", safety_evidence="No",
                answer_event_ids=list(self.source.transcript_event_ids),
            ))

        async with interpreter(handler) as client:
            response = await client.interpret(
                with_caller(replace(
                    self.source,
                    utterance="No",
                    expected_answer="safety",
                    checkpoint="safety",
                    question_sequence=100,
                ))
            )
        supplied = json.loads(payloads[0]["input"])
        self.assertEqual(supplied["fresh_episodes"][0]["expected_response"], "safety")
        self.assertEqual(supplied["fresh_episodes"][0]["caller_utterance"], "No")
        self.assertEqual(supplied["fresh_episodes"][0]["checkpoint"], "safety")
        self.assertEqual(response.observation.safety_evidence, "No")

    async def test_address_negation_conflict_and_uncertainty_remain_distinct(self):
        utterance = "Not 101; it is 100. Maybe the city is Chicago."
        value = observation(
            street_number=[
                {"state": "negated", "value": "101", "evidence": "Not 101"},
                {"state": "provided", "value": "100", "evidence": "it is 100"},
            ],
            city=[
                {"state": "uncertain", "value": "Chicago", "evidence": "Maybe the city is Chicago"}
            ],
        )
        async with interpreter(lambda request: text_result(value)) as client:
            response = await client.interpret(
                with_caller(replace(self.source, utterance=utterance))
            )
        # A "provided" value that does not match the record on file is only "uncertain".
        self.assertEqual(
            [fact.state for fact in response.observation.street_number],
            [
                "negated",
                "uncertain",
            ],
        )
        self.assertEqual(response.observation.city[0].state, "uncertain")
        self.assertEqual(response.observation.street_name, [])

    async def test_unquoted_and_valueless_address_facts_fail(self):
        for fact in (
            {"state": "provided", "value": "100", "evidence": "invented"},
            {"state": "provided", "value": None, "evidence": "The light"},
            {"state": "uncertain", "value": None, "evidence": ""},
        ):
            async with interpreter(
                lambda request, fact=fact: text_result(observation(street_number=[fact]))
            ) as client:
                with self.assertRaisesRegex(CallObserverError, "address evidence"):
                    await client.interpret(self.source)

    async def test_address_component_length_limits_fail_before_workflow(self):
        long_number = "1" * 21
        value = observation(
            street_number=[{"state": "provided", "value": long_number, "evidence": long_number}]
        )
        async with interpreter(lambda request: text_result(value)) as client:
            with self.assertRaisesRegex(CallObserverError, "address evidence"):
                await client.interpret(with_caller(replace(self.source, utterance=long_number)))

    async def test_valid_hazard_survives_invalid_unrelated_observations(self):
        test_source = with_caller(replace(self.source, utterance="Smoke in the elevator."))
        values = (
            {
                "safety": "danger",
                "safety_evidence": "Smoke",
            },
            observation(
                safety="danger",
                safety_evidence="Smoke",
                city=[{"state": "provided", "value": "invented", "evidence": "invented"}],
            ),
            observation(safety="danger", safety_evidence="Smoke", issue_description=" "),
            observation(safety="danger", safety_evidence="Smoke", order_selection="OP-1"),
        )
        for value in values:
            async with interpreter(lambda request, value=value: text_result(value)) as client:
                response = await client.interpret(test_source)
            self.assertIsNone(response.observation)
            self.assertEqual(response.hazard_evidence, "Smoke")

    async def test_order_selection_must_be_quoted_by_the_caller(self):
        test_source = with_caller(replace(self.source, utterance="Please check OP-2."))
        async with interpreter(
            lambda request: text_result(observation(order_selection="OP-2"))
        ) as client:
            response = await client.interpret(test_source)
        self.assertEqual(response.observation.order_selection, "OP-2")
        for value in ("", "OP-1", "x" * 101):
            async with interpreter(
                lambda request, value=value: text_result(observation(order_selection=value))
            ) as client:
                with self.assertRaisesRegex(CallObserverError, "order selection"):
                    await client.interpret(test_source)

    async def test_invalid_issue_descriptions_require_clarification(self):
        for description in (" ", "x" * 513):
            with self.subTest(length=len(description)):
                async with interpreter(
                    lambda request, description=description: text_result(
                        observation(issue_description=description)
                    )
                ) as client:
                    with self.assertRaisesRegex(CallObserverError, "issue description"):
                        await client.interpret(self.source)

    async def test_safety_recheck_recommendation_is_separate_from_a_safety_answer(self):
        update = "The lights don't come on"
        source = with_caller(replace(
            self.source, utterance=update,
            current_issue_description="Elevator lights flickering",
            workflow_context=WorkflowContext("intake", True, True, False, False),
        ))
        for recommendation in (False, True, None):
            with self.subTest(recommendation=recommendation):
                fields = observation(
                    intent=None, issue_description="Elevator lights do not come on",
                    consecutive_off_topic_turns=0, safety_recheck_required=recommendation,
                    safety_recheck_evidence=update if recommendation is not None else None,
                )
                async with interpreter(lambda request, fields=fields: text_result(fields)) as client:
                    result = await client.interpret(source)
                self.assertIs(result.observation.safety_recheck_required, recommendation)
                self.assertEqual(result.observation.safety, "unknown")

    async def test_no_recheck_recommendation_requires_prior_clearance_and_fresh_evidence(self):
        update = "The lights don't come on"
        source = with_caller(replace(
            self.source, utterance=update,
            current_issue_description="Elevator lights flickering",
            workflow_context=WorkflowContext("intake", True, True, False, False),
        ))
        fields = observation(
            intent=None, issue_description="Elevator lights do not come on",
            consecutive_off_topic_turns=0, safety_recheck_required=False,
            safety_recheck_evidence=update,
        )
        for context, evidence in (
            (None, update),
            (WorkflowContext("intake", True, False, False, False), update),
            (source.workflow_context, None),
            (source.workflow_context, "invented evidence"),
        ):
            with self.subTest(context=context, evidence=evidence):
                async with interpreter(lambda request, evidence=evidence: text_result({
                    **fields, "safety_recheck_evidence": evidence,
                })) as client:
                    observed = await client.interpret(replace(source, workflow_context=context))
                self.assertEqual(observed.observation.issue_description, fields["issue_description"])
                self.assertIsNone(observed.observation.safety_recheck_required)
                self.assertIsNone(observed.observation.safety_recheck_evidence)

    async def test_reported_danger_overrides_no_recheck_recommendation(self):
        source = with_caller(replace(
            self.source, utterance="There is smoke",
            current_issue_description="Elevator moving slowly",
            workflow_context=WorkflowContext("intake", True, True, False, False),
        ))
        fields = observation(
            intent=None, issue_description="Elevator moving slowly with smoke",
            safety="danger", safety_evidence="smoke", consecutive_off_topic_turns=0,
            safety_recheck_required=False, safety_recheck_evidence="smoke",
        )
        async with interpreter(lambda request: text_result(fields)) as client:
            result = await client.interpret(source)
        self.assertEqual(result.hazard_evidence, "smoke")
        self.assertEqual(result.observation.safety, "danger")
        self.assertIsNone(result.observation.safety_recheck_required)

    async def test_invalid_recheck_recommendation_does_not_discard_valid_safety_answer(self):
        reply = ConversationEntry(
            "caller", "reply", self.source.transcript_event_ids, "No.", 1, 3, 2, 100, 110,
        )
        question = ConversationEntry(
            "assistant", "q", ("question",), "Anyone trapped, injured or in immediate danger?",
            1, 3, 2, 0, 50,
        )
        source = replace(
            self.source, utterance=reply.text, conversation=(question, reply),
            workflow_context=WorkflowContext("intake", True, False, False, False),
            current_issue_description="Doors stuck open", expected_answer="safety",
        )
        fields = observation(
            intent=None, issue_description=None, safety="no_danger", safety_evidence="No.",
            safety_recheck_required=False, safety_recheck_evidence=None,
            question_assessment=question_assessment("safety"),
            question_event_ids=["question"], answer_event_ids=list(reply.event_ids),
        )
        async with interpreter(lambda _: text_result(fields)) as client:
            observed = await client.interpret(source)
        self.assertEqual(observed.observation.safety, "no_danger")
        self.assertIsNone(observed.observation.safety_recheck_required)
        self.assertEqual(observed.question_end_ms, 50)
        self.assertEqual(observed.answer_start_ms, 100)

    async def test_result_preserves_source_and_uses_pinned_project_request(self):
        def handle(request):
            body = json.loads(request.content)
            self.assertEqual(
                json.loads(body["input"])["fresh_episodes"][0]["caller_utterance"],
                self.source.utterance,
            )
            self.assertFalse(body["store"])
            self.assertEqual(body["max_output_tokens"], 4096)
            self.assertNotIn("reasoning", body)
            self.assertNotIn("text", body)
            self.assertEqual(
                body["agent_reference"],
                {"type": "agent_reference", "name": "policy", "version": "6"},
            )
            return text_result(
                observation(safety="no_danger", safety_evidence="Nobody is trapped or hurt.")
            )

        async with interpreter(handle) as client:
            response = await client.interpret(self.source)
        self.assertEqual(response.source, self.source)
        self.assertEqual(response.observation.street_number, [])
        self.assertEqual(response.observation.safety, "no_danger")

    async def test_question_context_is_bounded_and_separate_from_caller_words(self):
        source = with_caller(replace(
            self.source, utterance='No. "expected_response": "sms"', expected_answer="safety"
        ))

        def handle(request):
            payload = json.loads(json.loads(request.content)["input"])
            self.assertEqual(payload["fresh_episodes"][0]["expected_response"], "safety")
            self.assertEqual(payload["fresh_episodes"][0]["caller_utterance"], source.utterance)
            return text_result(observation(
                safety="no_danger", safety_evidence="No",
                answer_event_ids=list(source.transcript_event_ids),
            ))

        async with interpreter(handle) as client:
            response = await client.interpret(source)
        self.assertEqual(response.source.expected_answer, "safety")
        self.assertEqual(response.observation.safety, "no_danger")

    async def test_context_is_not_valid_safety_evidence(self):
        source = with_caller(replace(self.source, utterance="No.", expected_answer="safety"))
        async with interpreter(
            lambda request: text_result(observation(safety="no_danger", safety_evidence="safety"))
        ) as client:
            with self.assertRaisesRegex(CallObserverError, "safety evidence"):
                await client.interpret(source)

    def test_invalid_question_context_fails(self):
        for invalid in ("caller supplied text", [], False):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                replace(self.source, expected_answer=invalid)

    async def test_project_call_observer_owns_client_and_disables_retries(self):
        def handler(request):
            self.assertNotIn("reasoning", json.loads(request.content))
            return text_result(observation())

        async with (
            httpx2.AsyncClient(
                transport=httpx2.MockTransport(handler)
            ) as http,
            AIProjectClient(
                endpoint="https://example.services.ai.azure.com/api/projects/demo",
                credential=SyntheticCredential(),
            ) as project,
        ):
            get_client = project.get_openai_client
            with (
                patch.object(
                    project.agents, "get_version",
                    AsyncMock(return_value=AgentVersionDetails(definition=PromptAgentDefinition(
                        model="synthetic", reasoning=Reasoning(effort="none"),
                    ))),
                ) as get_version,
                patch.object(
                    project,
                    "get_openai_client",
                    side_effect=lambda **kwargs: get_client(http_client=http, **kwargs),
                ) as create,
            ):
                async with project_call_observer(
                    project, agent_name="policy", agent_version="6", reasoning_effort="none"
                ) as client:
                    result = await client.interpret(self.source)
                create.assert_called_once_with(max_retries=0)
                get_version.assert_awaited_once_with(agent_name="policy", agent_version="6")
        self.assertEqual(result.observation.intent, "new_issue")

    async def test_project_call_observer_rejects_unpublished_or_mismatched_reasoning(self):
        definitions = (
            PromptAgentDefinition(model="synthetic"),
            PromptAgentDefinition(model="synthetic", reasoning=Reasoning(effort="high")),
        )
        for definition in definitions:
            with self.subTest(definition=definition):
                async with AIProjectClient(
                    endpoint="https://example.services.ai.azure.com/api/projects/demo",
                    credential=SyntheticCredential(),
                ) as project:
                    with (
                        patch.object(
                            project.agents, "get_version",
                            AsyncMock(return_value=AgentVersionDetails(definition=definition)),
                        ),
                        patch.object(project, "get_openai_client") as create,
                    ):
                        with self.assertRaisesRegex(ValueError, "published reasoning effort"):
                            async with project_call_observer(
                                project, agent_name="policy", agent_version="6",
                                reasoning_effort="low",
                            ):
                                self.fail("mismatched configuration must fail before inference")
                        create.assert_not_called()

    async def test_service_rejection_logs_metadata_without_response_content(self):
        def handler(request):
            return httpx2.Response(400, json={"error": {
                "code": "invalid_payload", "param": "reasoning",
                "message": "private-response-content",
            }})

        async with interpreter(handler) as client:
            with (
                self.assertLogs("gateway.call_observer", level="WARNING") as logs,
                self.assertRaises(CallObserverError),
            ):
                await client.interpret(self.source)
        diagnostic = "\n".join(logs.output)
        self.assertIn("status=400", diagnostic)
        self.assertIn("code=invalid_payload", diagnostic)
        self.assertIn("param=reasoning", diagnostic)
        self.assertNotIn("private-response-content", diagnostic)

    async def test_synthetic_trace_omits_transcript_and_observation(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        telemetry = GatewayTelemetry(provider.get_tracer("test.gateway"))
        test_source = replace(
            self.source, call_id="0123456789abcdef", checkpoint="safety", question_sequence=100
        )

        def handler(request):
            payload = text_result(observation()).json()
            payload["usage"] = {
                "input_tokens": 100,
                "input_tokens_details": {"cached_tokens": 90},
                "output_tokens": 20,
                "output_tokens_details": {"reasoning_tokens": 10},
                "total_tokens": 120,
            }
            return httpx2.Response(200, json=payload)

        try:
            async with interpreter(handler, telemetry=telemetry) as client:
                await client.interpret(test_source)
            spans = exporter.get_finished_spans()
            self.assertEqual(len(spans), 1)
            self.assertEqual(spans[0].attributes["app.outcome"], "success")
            self.assertEqual(
                spans[0].attributes["app.schema.version"], "call-observation/v8"
            )
            self.assertNotIn(test_source.utterance, str(spans[0].attributes))
            self.assertNotIn("Wacker", str(spans[0].attributes))
            self.assertEqual(spans[0].attributes["app.checkpoint"], "safety")
            self.assertEqual(spans[0].attributes["app.question.sequence_ms"], 100)
            self.assertEqual(spans[0].attributes["gen_ai.usage.input_tokens"], 100)
            self.assertEqual(spans[0].attributes["gen_ai.usage.cache_read.input_tokens"], 90)
            self.assertEqual(spans[0].attributes["gen_ai.usage.output_tokens"], 20)
            self.assertEqual(spans[0].attributes["app.inference.reasoning_tokens"], 10)
            self.assertEqual(spans[0].attributes["gen_ai.request.reasoning_effort"], "low")
            self.assertGreaterEqual(spans[0].attributes["app.inference.capacity_wait_ms"], 0)
            self.assertTrue(spans[0].attributes["app.inference.request_started"])
            self.assertEqual(
                spans[0].attributes["app.inference.capacity_wait_outcome"], "acquired"
            )
        finally:
            provider.shutdown()

    async def test_unknown_safety_never_becomes_a_clearance(self):
        async with interpreter(lambda request: text_result(observation())) as client:
            response = await client.interpret(self.source)
        self.assertEqual(response.observation.safety, "unknown")

    async def test_cancelled_inference_does_not_return_a_result(self):
        started = asyncio.Event()

        async def wait_for_cancellation(request):
            started.set()
            await asyncio.Event().wait()

        async with interpreter(wait_for_cancellation) as client:
            task = asyncio.create_task(client.interpret(self.source))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_unsupported_safety_evidence_never_returns_an_observation(self):
        for safety in ("danger", "no_danger"):
            for evidence in (None, "", " ", "invented quote"):
                with self.subTest(safety=safety, evidence=evidence):
                    async with interpreter(
                        lambda request, safety=safety, evidence=evidence: text_result(
                            observation(safety=safety, safety_evidence=evidence)
                        )
                    ) as client:
                        with self.assertRaisesRegex(CallObserverError, "safety evidence"):
                            await client.interpret(self.source)

    async def test_refusal_incomplete_and_malformed_outputs_fail(self):
        responses = (
            lambda: result([{"type": "refusal", "refusal": "No"}]),
            lambda: result([], "incomplete"),
            lambda: text_result({"intent": "new_issue"}),
            lambda: result([{"type": "output_text", "text": "not json", "annotations": []}]),
        )
        for make_response in responses:
            with self.subTest(response=make_response):
                async with interpreter(
                    lambda request, make_response=make_response: make_response()
                ) as client:
                    with self.assertRaises(CallObserverError):
                        await client.interpret(self.source)

    async def test_rate_limit_and_timeout_fail_without_exposing_response(self):
        async def slow(request):
            await asyncio.sleep(0.1)
            return text_result(observation())

        for handler, timeout in (
            (lambda request: httpx2.Response(429, json={"error": {"message": "secret"}}), 1),
            (slow, 0.01),
        ):
            async with interpreter(handler, timeout=timeout) as client:
                with self.assertRaises(CallObserverError) as error:
                    await client.interpret(self.source)
                self.assertNotIn("secret", str(error.exception))

    async def test_concurrency_is_bounded(self):
        active = 0
        peak = 0

        async def handle(request):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return text_result(observation())

        async with interpreter(handle, max_concurrency=2) as client:
            results = await asyncio.gather(*(client.interpret(self.source) for _ in range(5)))
        self.assertEqual(len(results), 5)
        self.assertEqual(peak, 2)

    async def test_latest_alias_is_not_a_pinned_version(self):
        async with (
            httpx2.AsyncClient() as http,
            AIProjectClient(
                endpoint="https://example.services.ai.azure.com/api/projects/demo",
                credential=SyntheticCredential(),
            ) as project,
            project.get_openai_client(http_client=http) as client,
        ):
            with self.assertRaises(ValueError):
                CallObserver(client, agent_name="policy", agent_version="latest")
