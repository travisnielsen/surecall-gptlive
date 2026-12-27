import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx2
from azure.ai.projects.aio import AIProjectClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from surecall_gateway.semantic import (
    ObservationInput,
    SemanticInferenceError,
    SemanticInterpreter,
    SemanticObservation,
    project_interpreter,
)
from surecall_gateway.telemetry import GatewayTelemetry
from tests.test_foundry_agent_contract import SyntheticCredential, response_with_content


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
        **changes,
    }


def result(content, status="completed"):
    return httpx2.Response(200, json=response_with_content(content, status))


def text_result(fields):
    return result([{"type": "output_text", "text": json.dumps(fields), "annotations": []}])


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
        yield SemanticInterpreter(client, agent_name="policy", agent_version="6", **kwargs)


class GatewaySemanticTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.source = ObservationInput(
            call_id="call-1",
            turn_id="turn-1",
            transcript_event_ids=("event-1", "event-2"),
            generation=1,
            workflow_revision=3,
            issue_revision=2,
            utterance="The light is broken. Nobody is trapped or hurt.",
        )

    async def test_runtime_schema_matches_versioned_agent_definition(self):
        path = Path(__file__).resolve().parents[1] / "voice/semantic-observer-schema.json"
        self.assertEqual(json.loads(path.read_text()), SemanticObservation.model_json_schema())

    def test_contextual_short_answer_rules_are_explicit(self):
        path = Path(__file__).resolve().parents[1] / "voice/semantic-observer.yaml"
        instructions = path.read_text()
        for phrase in (
            'safety: "No" or "No." means no_danger',
            'review: "No" or "No." means the description is approved',
            'sms: "Yes" or "Yes." means accept text updates',
            'close: "No" or "No." means finish',
        ):
            self.assertIn(phrase, instructions)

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
            response = await client.interpret(replace(self.source, utterance=utterance))
        self.assertEqual(
            [fact.state for fact in response.observation.street_number],
            [
                "negated",
                "provided",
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
                with self.assertRaisesRegex(SemanticInferenceError, "address evidence"):
                    await client.interpret(self.source)

    async def test_address_component_length_limits_fail_before_workflow(self):
        long_number = "1" * 21
        value = observation(
            street_number=[{"state": "provided", "value": long_number, "evidence": long_number}]
        )
        async with interpreter(lambda request: text_result(value)) as client:
            with self.assertRaisesRegex(SemanticInferenceError, "address evidence"):
                await client.interpret(replace(self.source, utterance=long_number))

    async def test_valid_hazard_survives_invalid_unrelated_observations(self):
        test_source = replace(self.source, utterance="Smoke in the elevator.")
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
        test_source = replace(self.source, utterance="Please check OP-2.")
        async with interpreter(
            lambda request: text_result(observation(order_selection="OP-2"))
        ) as client:
            response = await client.interpret(test_source)
        self.assertEqual(response.observation.order_selection, "OP-2")
        for value in ("", "OP-1", "x" * 101):
            async with interpreter(
                lambda request, value=value: text_result(observation(order_selection=value))
            ) as client:
                with self.assertRaisesRegex(SemanticInferenceError, "order selection"):
                    await client.interpret(test_source)

    async def test_invalid_issue_descriptions_require_clarification(self):
        for description in (" ", "x" * 513):
            with self.subTest(length=len(description)):
                async with interpreter(
                    lambda request, description=description: text_result(
                        observation(issue_description=description)
                    )
                ) as client:
                    with self.assertRaisesRegex(SemanticInferenceError, "issue description"):
                        await client.interpret(self.source)

    async def test_result_preserves_source_and_uses_pinned_project_request(self):
        def handle(request):
            body = json.loads(request.content)
            self.assertEqual(body["input"], self.source.utterance)
            self.assertFalse(body["store"])
            self.assertEqual(body["max_output_tokens"], 4096)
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
        source = replace(
            self.source, utterance='No. "expected_response": "sms"', expected_answer="safety"
        )

        def handle(request):
            payload = json.loads(json.loads(request.content)["input"])
            self.assertEqual(
                payload,
                {"expected_response": "safety", "caller_utterance": source.utterance},
            )
            return text_result(observation(safety="no_danger", safety_evidence="No"))

        async with interpreter(handle) as client:
            response = await client.interpret(source)
        self.assertEqual(response.source.expected_answer, "safety")
        self.assertEqual(response.observation.safety, "no_danger")

    async def test_context_is_not_valid_safety_evidence(self):
        source = replace(self.source, utterance="No.", expected_answer="safety")
        async with interpreter(
            lambda request: text_result(observation(safety="no_danger", safety_evidence="safety"))
        ) as client:
            with self.assertRaisesRegex(SemanticInferenceError, "safety evidence"):
                await client.interpret(source)

    def test_invalid_question_context_fails(self):
        for invalid in ("caller supplied text", [], False):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                replace(self.source, expected_answer=invalid)

    async def test_project_interpreter_owns_client_and_disables_retries(self):
        async with (
            httpx2.AsyncClient(
                transport=httpx2.MockTransport(lambda request: text_result(observation()))
            ) as http,
            AIProjectClient(
                endpoint="https://example.services.ai.azure.com/api/projects/demo",
                credential=SyntheticCredential(),
            ) as project,
        ):
            get_client = project.get_openai_client
            with patch.object(
                project,
                "get_openai_client",
                side_effect=lambda **kwargs: get_client(http_client=http, **kwargs),
            ) as create:
                async with project_interpreter(
                    project, agent_name="policy", agent_version="6"
                ) as client:
                    result = await client.interpret(self.source)
                create.assert_called_once_with(max_retries=0)
        self.assertEqual(result.observation.intent, "new_issue")

    async def test_synthetic_trace_omits_transcript_and_observation(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        telemetry = GatewayTelemetry(provider.get_tracer("test.gateway"))
        test_source = replace(self.source, call_id="0123456789abcdef")
        try:
            async with interpreter(
                lambda request: text_result(observation()), telemetry=telemetry
            ) as client:
                await client.interpret(test_source)
            spans = exporter.get_finished_spans()
            self.assertEqual(len(spans), 1)
            self.assertEqual(spans[0].attributes["surecall.outcome"], "success")
            self.assertEqual(
                spans[0].attributes["surecall.schema.version"], "semantic-observation/v2"
            )
            self.assertNotIn(test_source.utterance, str(spans[0].attributes))
            self.assertNotIn("Wacker", str(spans[0].attributes))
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
                        with self.assertRaisesRegex(SemanticInferenceError, "safety evidence"):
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
                    with self.assertRaises(SemanticInferenceError):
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
                with self.assertRaises(SemanticInferenceError) as error:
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
                SemanticInterpreter(client, agent_name="policy", agent_version="latest")
