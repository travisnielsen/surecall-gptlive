import json
import unittest
from pathlib import Path
from types import TracebackType
from typing import Literal

import httpx2
from azure.ai.projects.aio import AIProjectClient
from azure.core.credentials import AccessToken
from openai import APITimeoutError
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class SyntheticObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal["new_issue", "status"] | None = Field(
        description=(
            "Classify an issue report or a request for existing work-order status. "
            "Accepting text updates is not a status request. Otherwise null."
        )
    )
    street_number: str | None
    street_name: str | None
    city: str | None
    issue_description: str | None = Field(
        description=(
            "Specific issue details supplied in this utterance. "
            "A reference to or approval of an existing description is not itself a description."
        )
    )
    safety: Literal["danger", "no_danger", "unknown"] = Field(
        description=(
            "Use danger for a reported immediate hazard. Use no_danger only for an explicit "
            "denial of danger. If no safety answer is given or it is unclear, use unknown."
        )
    )
    safety_evidence: str | None = Field(
        description=(
            "Exact words from this utterance supporting the safety classification. "
            "Null when there is no relevant statement."
        )
    )
    review_decision: Literal["approve", "change"] | None
    sms_decision: Literal["accept", "decline"] | None
    order_selection: str | None
    close_decision: Literal["finish", "continue"] | None
    topic: Literal["relevant", "off_topic", "ambiguous"] = Field(
        description=(
            "Use relevant if any part concerns the business flow, even if other parts are off "
            "topic; use off_topic only when none of it concerns the business flow."
        )
    )


class SyntheticCredential:
    async def __aenter__(self):
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        await self.close()

    async def get_token(self, *scopes, **kwargs):
        return AccessToken("synthetic-token", 2000000000)

    async def close(self):
        pass


def response_with_content(content, status="completed"):
    return {
        "id": "resp_synthetic",
        "object": "response",
        "created_at": 1,
        "status": status,
        "model": "synthetic-model",
        "output": [
            {
                "id": "msg_synthetic",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": content,
            }
        ],
        "parallel_tool_calls": False,
        "tool_choice": "none",
        "tools": [],
    }


class FoundryAgentContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_schema_matches_versioned_agent_definition(self):
        schema_path = (
            Path(__file__).resolve().parents[1] / "voice/semantic-observer-probe-schema.json"
        )
        self.assertEqual(
            json.loads(schema_path.read_text()), SyntheticObservation.model_json_schema()
        )

    async def create_response(self, handler):
        transport = httpx2.MockTransport(handler)
        async with (
            httpx2.AsyncClient(transport=transport) as http,
            AIProjectClient(
                endpoint="https://example.services.ai.azure.com/api/projects/demo",
                credential=SyntheticCredential(),
            ) as project,
        ):
            async with project.get_openai_client(http_client=http, max_retries=0) as client:
                return await client.responses.create(
                    input="Synthetic caller utterance.",
                    store=False,
                    extra_body={
                        "agent_reference": {
                            "type": "agent_reference",
                            "name": "synthetic-policy",
                            "version": "2",
                        }
                    },
                )

    async def test_project_request_carries_versioned_agent_without_request_time_format(self):
        fields = {
            "intent": "new_issue",
            "street_number": "100",
            "street_name": "Wacker Drive",
            "city": "Chicago",
            "issue_description": "Broken light in elevator 3",
            "safety": "unknown",
            "safety_evidence": None,
            "review_decision": None,
            "sms_decision": None,
            "order_selection": None,
            "close_decision": None,
            "topic": "relevant",
        }

        def handle(request):
            self.assertEqual(request.url.path, "/api/projects/demo/openai/v1/responses")
            body = json.loads(request.content)
            self.assertEqual(
                body["agent_reference"],
                {"type": "agent_reference", "name": "synthetic-policy", "version": "2"},
            )
            self.assertFalse(body["store"])
            self.assertNotIn("text", body)
            return httpx2.Response(
                200,
                json=response_with_content(
                    [{"type": "output_text", "text": json.dumps(fields), "annotations": []}]
                ),
            )

        response = await self.create_response(handle)
        self.assertEqual(response.status, "completed")
        self.assertEqual(
            SyntheticObservation.model_validate_json(response.output_text),
            SyntheticObservation(**fields),
        )

    async def test_refusal_produces_no_parsed_observation(self):
        response = await self.create_response(
            lambda request: httpx2.Response(
                200,
                json=response_with_content(
                    [{"type": "refusal", "refusal": "Cannot interpret this input."}]
                ),
            )
        )
        self.assertEqual(response.output_text, "")

    async def test_missing_fields_are_not_accepted_as_observations(self):
        with self.assertRaises(ValidationError):
            response = await self.create_response(
                lambda request: httpx2.Response(
                    200,
                    json=response_with_content(
                        [
                            {
                                "type": "output_text",
                                "text": '{"intent":"new_issue"}',
                                "annotations": [],
                            }
                        ]
                    ),
                )
            )
            SyntheticObservation.model_validate_json(response.output_text)

    async def test_incomplete_response_is_identifiable(self):
        response = await self.create_response(
            lambda request: httpx2.Response(200, json=response_with_content([], "incomplete"))
        )
        self.assertEqual(response.status, "incomplete")
        self.assertEqual(response.output_text, "")

    async def test_timeout_is_not_returned_as_an_observation(self):
        def handle(request):
            raise httpx2.ReadTimeout("Synthetic timeout", request=request)

        with self.assertRaises(APITimeoutError):
            await self.create_response(handle)
