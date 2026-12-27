from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal

from azure.ai.projects.aio import AIProjectClient
from openai import APIError, AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .telemetry import GatewayTelemetry

OBSERVATION_SCHEMA_VERSION = "semantic-observation/v2"

ExpectedAnswer = Literal[
    "intent", "address", "safety", "review", "sms", "order", "close", "handoff"
]
_EXPECTED_ANSWERS = frozenset(
    {"intent", "address", "safety", "review", "sms", "order", "close", "handoff"}
)


class AddressFact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    state: Literal["provided", "negated", "uncertain"] = Field(
        description="Whether the caller supplies, explicitly denies, or is unsure of this value."
    )
    value: str | None = Field(
        description="The stated or denied value; null when an uncertain value is unspecified."
    )
    evidence: str = Field(
        description="Exact caller words supporting this fact, including any denial or uncertainty."
    )


class SemanticObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    intent: Literal["new_issue", "status"] | None = Field(
        description=(
            "Classify an issue report or a request for existing work-order status. "
            "Accepting text updates is not a status request. Otherwise null."
        )
    )
    street_number: list[AddressFact] = Field(
        description="All street-number observations; an empty list means no number was mentioned."
    )
    street_name: list[AddressFact] = Field(
        description="All street-name observations; an empty list means no street was mentioned."
    )
    city: list[AddressFact] = Field(
        description="All city observations; an empty list means no city was mentioned."
    )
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


@dataclass(frozen=True, slots=True)
class ObservationInput:
    call_id: str
    turn_id: str
    transcript_event_ids: tuple[str, ...]
    generation: int
    workflow_revision: int
    issue_revision: int
    utterance: str = field(repr=False)
    expected_answer: ExpectedAnswer | None = None

    def __post_init__(self) -> None:
        if (
            not self.call_id.strip()
            or len(self.call_id) > 128
            or not self.turn_id.strip()
            or len(self.turn_id) > 128
            or not self.transcript_event_ids
            or len(self.transcript_event_ids) > 256
            or any(not item.strip() or len(item) > 128 for item in self.transcript_event_ids)
            or self.generation < 0
            or self.workflow_revision < 0
            or self.issue_revision < 0
            or not self.utterance.strip()
            or len(self.utterance) > 16384
            or (
                self.expected_answer is not None
                and (
                    not isinstance(self.expected_answer, str)
                    or self.expected_answer not in _EXPECTED_ANSWERS
                )
            )
        ):
            raise ValueError("invalid observation input")


@dataclass(frozen=True, slots=True)
class ObservationResult:
    source: ObservationInput
    observation: SemanticObservation | None = field(repr=False)
    hazard_evidence: str | None = field(default=None, repr=False)


class SemanticInferenceError(RuntimeError):
    """No usable observation was produced."""


class SemanticInterpreter:
    def __init__(
        self,
        client: AsyncOpenAI,
        *,
        agent_name: str,
        agent_version: str,
        timeout: float = 30,
        max_concurrency: int = 2,
        telemetry: GatewayTelemetry | None = None,
    ) -> None:
        if (
            not agent_name.strip()
            or not agent_version.strip()
            or agent_name != agent_name.strip()
            or agent_version != agent_version.strip()
            or not agent_version.isdecimal()
            or int(agent_version) < 1
            or timeout <= 0
            or max_concurrency < 1
        ):
            raise ValueError("invalid semantic interpreter configuration")
        self._client = client
        self._agent_name = agent_name
        self._agent_version = agent_version
        self._timeout = timeout
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._telemetry = telemetry

    async def interpret(self, source: ObservationInput) -> ObservationResult:
        if self._telemetry is None or not self._telemetry.enabled:
            return await self._interpret(source)
        with self._telemetry.span(
            "gateway.semantic.observe",
            call_id=source.call_id,
            turn_id=source.turn_id,
            agent_name=self._agent_name,
            agent_version=self._agent_version,
            schema_version=OBSERVATION_SCHEMA_VERSION,
        ):
            return await self._interpret(source)

    async def _interpret(self, source: ObservationInput) -> ObservationResult:
        model_input = (
            json.dumps(
                {"expected_response": source.expected_answer, "caller_utterance": source.utterance},
                ensure_ascii=False,
            )
            if source.expected_answer is not None
            else source.utterance
        )
        try:
            async with asyncio.timeout(self._timeout), self._semaphore:
                response = await self._client.responses.create(
                    input=model_input,
                    store=False,
                    max_output_tokens=4096,
                    extra_body={
                        "agent_reference": {
                            "type": "agent_reference",
                            "name": self._agent_name,
                            "version": self._agent_version,
                        }
                    },
                )
        except TimeoutError:
            raise SemanticInferenceError("Semantic inference timed out") from None
        except APIError:
            raise SemanticInferenceError("Semantic inference service request failed") from None
        if response.status != "completed":
            raise SemanticInferenceError("Semantic inference response was not completed")
        for item in response.output:
            if item.type == "message" and any(part.type == "refusal" for part in item.content):
                raise SemanticInferenceError("Semantic inference was refused")
        if len(response.output_text) > 32768:
            raise SemanticInferenceError("Semantic inference response exceeded limit")
        try:
            data = json.loads(response.output_text)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise SemanticInferenceError("Semantic inference response was invalid") from None
        evidence = data.get("safety_evidence") if isinstance(data, dict) else None
        hazard_evidence = (
            evidence
            if isinstance(data, dict)
            and data.get("safety") == "danger"
            and isinstance(evidence, str)
            and evidence.strip()
            and evidence in source.utterance
            else None
        )
        try:
            observation = SemanticObservation.model_validate(data)
        except ValidationError:
            if hazard_evidence is not None:
                return ObservationResult(source, None, hazard_evidence)
            raise SemanticInferenceError("Semantic inference response was invalid") from None
        if observation.issue_description is not None and (
            not observation.issue_description.strip() or len(observation.issue_description) > 512
        ):
            if hazard_evidence is not None:
                return ObservationResult(source, None, hazard_evidence)
            raise SemanticInferenceError("Semantic issue description was invalid")
        if observation.order_selection is not None and (
            not observation.order_selection.strip()
            or len(observation.order_selection) > 100
            or observation.order_selection not in source.utterance
        ):
            if hazard_evidence is not None:
                return ObservationResult(source, None, hazard_evidence)
            raise SemanticInferenceError("Semantic order selection was not quoted by the caller")
        for facts, limit in (
            (observation.street_number, 20),
            (observation.street_name, 80),
            (observation.city, 80),
        ):
            if len(facts) > 8:
                if hazard_evidence is not None:
                    return ObservationResult(source, None, hazard_evidence)
                raise SemanticInferenceError("Semantic address observations exceeded limit")
            for fact in facts:
                if (
                    not fact.evidence.strip()
                    or fact.evidence not in source.utterance
                    or (fact.value is not None and len(fact.value) > limit)
                    or (
                        fact.state in {"provided", "negated"}
                        and (fact.value is None or not fact.value.strip())
                    )
                ):
                    if hazard_evidence is not None:
                        return ObservationResult(source, None, hazard_evidence)
                    raise SemanticInferenceError("Semantic address evidence was invalid")
        if observation.safety != "unknown" and (
            not observation.safety_evidence
            or not observation.safety_evidence.strip()
            or observation.safety_evidence not in source.utterance
        ):
            raise SemanticInferenceError("Semantic safety evidence was invalid")
        return ObservationResult(
            source=source, observation=observation, hazard_evidence=hazard_evidence
        )


@asynccontextmanager
async def project_interpreter(
    project: AIProjectClient,
    *,
    agent_name: str,
    agent_version: str,
    telemetry: GatewayTelemetry | None = None,
) -> AsyncIterator[SemanticInterpreter]:
    async with project.get_openai_client(max_retries=0) as client:
        yield SemanticInterpreter(
            client,
            agent_name=agent_name,
            agent_version=agent_version,
            telemetry=telemetry,
        )
