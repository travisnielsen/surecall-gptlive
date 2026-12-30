from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from string import punctuation
from typing import Literal

from azure.ai.projects.aio import AIProjectClient
from azure.ai.projects.models import PromptAgentDefinition
from azure.core.exceptions import AzureError
from openai import APIError, APIStatusError, AsyncOpenAI
from opentelemetry.trace import Span
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .call_context import CustomerAddress, OpenOrder
from .telemetry import GatewayTelemetry
from .transcript import ConversationEntry

OBSERVATION_SCHEMA_VERSION = "semantic-observation/v4"

ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]


def parse_reasoning_effort(value: str) -> ReasoningEffort:
    if value in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
        return value
    raise ValueError(
        "Observer reasoning effort must be none, minimal, low, medium, high, xhigh, or max"
    )


ExpectedAnswer = Literal[
    "intent", "address", "safety", "review", "sms", "order", "close", "handoff"
]
_EXPECTED_ANSWERS = frozenset(
    {"intent", "address", "safety", "review", "sms", "order", "close", "handoff"}
)
ObservationCheckpoint = Literal[
    "intent", "address", "description", "safety", "review", "sms", "order", "close", "handoff"
]
_CHECKPOINTS = _EXPECTED_ANSWERS | {"description"}
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WorkflowContext:
    """Gateway facts, not proof that the voice spoke or the caller heard a question."""

    phase: str
    address_verified: bool
    safety_cleared: bool
    issue_approved: bool
    text_updates_decided: bool
    pending_operation: str | None = None
    last_completed_operation: str | None = None


@dataclass(frozen=True, slots=True)
class ObservationContext:
    checkpoint: ObservationCheckpoint | None = None
    question_sequence: int | None = None
    request_revision: int = 0
    workflow_context: WorkflowContext | None = None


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
    match: Literal["matched", "mismatch", "uncertain"] | None = Field(
        default=None,
        description=(
            "For provided values, compare caller evidence to the private reference component. "
            "Allow equivalent spoken numbers, abbreviations and clear transcription variants, "
            "not different addresses. Never match an unstated component. Null without a reference."
        ),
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
            "Concise paraphrase of the specific issue details supplied in this utterance, "
            "without fillers or added facts. "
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
    consecutive_off_topic_turns: int | None = Field(
        default=None, ge=0, le=3,
        description=(
            "Event-driven checkpoints: current consecutive unrelated caller speech turns, "
            "derived from the conversation, capped at three. Relevant or mixed service speech "
            "resets the count. Do not count transcript fragments or delegation events as turns."
        ),
    )
    selected_order_id: str | None = Field(
        default=None, description="Unambiguous selection from reference_orders, else null."
    )
    duplicate_order_ids: list[str] | None = Field(
        default=None,
        description=(
            "For the current issue and reference_orders, IDs of existing matching issues. "
            "Empty only for a clear no-match; null if candidates or issue details are "
            "unavailable or the comparison is uncertain."
        ),
    )


class EpisodeObservation(SemanticObservation):
    turn_id: str
    question_event_ids: list[str] = Field(
        description=(
            "IDs from preceding assistant speech containing the question being answered. "
            "Must be nonempty when close_basis is question. Cite only current-request "
            "speech with the same generation and issue revision; use all relevant adjacent "
            "entries if a question spans provenance entries. Otherwise empty."
        ),
    )
    close_basis: Literal["explicit", "question"] | None
    close_evidence: str | None
    answer_event_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Native fresh caller event IDs supporting a question-dependent answer. "
            "Required for safety, review, SMS or question-based closing answers; "
            "empty when no question-dependent answer is supplied."
        ),
    )


class SemanticBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    observations: list[EpisodeObservation]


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
    checkpoint: ObservationCheckpoint | None = None
    question_sequence: int | None = None
    conversation: tuple[ConversationEntry, ...] = field(default=(), repr=False)
    context_available: bool = True
    purpose: Literal["routine", "policy"] = "routine"
    request_revision: int = 0
    event_driven: bool = False
    reference_address: CustomerAddress | None = field(default=None, repr=False)
    reference_orders: tuple[OpenOrder, ...] | None = field(default=None, repr=False)
    current_issue_description: str | None = field(default=None, repr=False)
    workflow_context: WorkflowContext | None = None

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
            or (self.checkpoint is not None and self.checkpoint not in _CHECKPOINTS)
            or (
                self.question_sequence is not None
                and (type(self.question_sequence) is not int or self.question_sequence < 0)
            )
        ):
            raise ValueError("invalid observation input")
        if (
            self.purpose not in {"routine", "policy"} or type(self.context_available) is not bool
            or type(self.request_revision) is not int or self.request_revision < 0
            or self.request_revision > self.workflow_revision
        ):
            raise ValueError("invalid observation purpose or context availability")
        encoded = json.dumps(
            [entry.payload() for entry in self.conversation],
            ensure_ascii=False, separators=(",", ":"),
        )
        if len(self.conversation) > 256 or len(encoded) > 16384:
            raise ValueError("conversation context limit exceeded")


@dataclass(frozen=True, slots=True)
class ObservationResult:
    source: ObservationInput
    observation: SemanticObservation | None = field(repr=False)
    hazard_evidence: str | None = field(default=None, repr=False)
    question_event_ids: tuple[str, ...] = ()
    close_basis: Literal["explicit", "question"] | None = None
    close_evidence: str | None = field(default=None, repr=False)
    question_end_ms: int | None = None
    answer_start_ms: int | None = None
    answer_end_ms: int | None = None


class SemanticFailureReason(StrEnum):
    UNAVAILABLE = "unavailable"
    CONTEXT = "context"
    TIMEOUT = "timeout"
    TRANSPORT = "transport"
    RESPONSE = "response"
    COVERAGE = "coverage"
    EVIDENCE = "evidence"
    CALLER_PROVENANCE = "caller_provenance"
    QUESTION_PROVENANCE = "question_provenance"
    CLOSING_PROVENANCE = "closing_provenance"


class SemanticInferenceError(RuntimeError):
    """No usable observation was produced."""

    def __init__(
        self, message: str, *, reason: SemanticFailureReason = SemanticFailureReason.UNAVAILABLE
    ) -> None:
        super().__init__(message)
        self.reason = reason


def _event_aliases(conversation: tuple[ConversationEntry, ...]) -> dict[str, str]:
    """One short model-facing ID per entry, so fragment IDs are neither sent nor echoed."""
    return {
        identifier: f"e{index}"
        for index, entry in enumerate(conversation, 1)
        for identifier in entry.event_ids
    }


def _with_native_event_ids(
    item: object, conversation: tuple[ConversationEntry, ...], aliases: dict[str, str]
) -> object:
    if not isinstance(item, dict):
        return item
    entries = {
        aliases[entry.event_ids[0]]: entry.event_ids for entry in conversation if entry.event_ids
    }
    restored = dict(item)
    # A question needs any one of its IDs; an answer must cover its whole entry.
    for key, limit in (("question_event_ids", 1), ("answer_event_ids", None)):
        cited = item.get(key)
        if isinstance(cited, list) and all(isinstance(value, str) for value in cited):
            restored[key] = [
                native for value in cited for native in entries.get(value, (value,))[:limit]
            ]
    return restored


_ADDRESS_KEYS = ("street_number", "street_name", "city")


def _unquoted(value: object) -> object:
    """The model sometimes wraps an exact quotation in an extra pair of quote marks."""
    if isinstance(value, str) and len(value) > 1 and value[0] + value[-1] in ('""', "“”"):
        return value[1:-1]
    return value


def _with_unquoted_evidence(item: object) -> object:
    if not isinstance(item, dict):
        return item
    cleaned = dict(item)
    for key in ("safety_evidence", "close_evidence"):
        if key in cleaned:
            cleaned[key] = _unquoted(cleaned[key])
    for key in _ADDRESS_KEYS:
        facts = cleaned.get(key)
        if isinstance(facts, list):
            cleaned[key] = [
                {**fact, "evidence": _unquoted(fact.get("evidence"))}
                if isinstance(fact, dict) else fact
                for fact in facts
            ]
    return cleaned


def _without_replayed_addresses(
    source: ObservationInput, observation: SemanticObservation
) -> SemanticObservation:
    """Ignore address facts restated from earlier speech; invented evidence still fails."""
    earlier = "".join(
        entry.text for entry in source.conversation
        if entry.role == "caller"
        and not set(entry.event_ids) & set(source.transcript_event_ids)
    )
    return observation.model_copy(update={
        key: [
            fact for fact in getattr(observation, key)
            if fact.evidence in source.utterance
            or not _closing_quote_is_grounded(fact.evidence, earlier)
        ]
        for key in _ADDRESS_KEYS
    })


def _closing_quote_is_grounded(evidence: str, utterance: str) -> bool:
    if evidence in utterance:
        return True
    spacing = str.maketrans({character: f" {character} " for character in punctuation})
    quoted = " ".join(evidence.translate(spacing).split())
    caller = " ".join(utterance.translate(spacing).split())
    return bool(quoted) and f" {quoted} " in f" {caller} "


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
        reasoning_effort: ReasoningEffort = "low",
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
        self._reasoning_effort: ReasoningEffort = parse_reasoning_effort(reasoning_effort)

    async def warm_up(self) -> None:
        """Pay the first-request connection and token costs before a caller is waiting."""
        started_at = time.monotonic()
        try:
            async with asyncio.timeout(self._timeout):
                await self._client.responses.create(
                    input=json.dumps({
                        "purpose": "routine", "context_available": True,
                        "conversation": [], "fresh_episodes": [],
                    }),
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
        except (APIError, AzureError, TimeoutError) as error:
            logger.warning("Observer warm-up failed: error_type=%s", type(error).__name__)
            return
        logger.debug(
            "Observer warm-up completed: duration_ms=%.0f", (time.monotonic() - started_at) * 1000
        )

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
            checkpoint=source.checkpoint,
            question_sequence=source.question_sequence,
        ) as span:
            return await self._interpret(source, span)

    async def _interpret(
        self, source: ObservationInput, span: Span | None = None
    ) -> ObservationResult:
        return (await self._request((source,), span))[0]

    async def interpret_batch(
        self, sources: tuple[ObservationInput, ...]
    ) -> tuple[ObservationResult, ...]:
        if not sources or len(sources) > 256:
            raise SemanticInferenceError(
                "invalid semantic batch size", reason=SemanticFailureReason.COVERAGE
            )
        first = sources[0]
        if (
            any(
                source.call_id != first.call_id
                or source.conversation != first.conversation
                or source.generation != first.generation
                or source.purpose != "routine"
                or not source.context_available
                for source in sources
            )
            or len({source.turn_id for source in sources}) != len(sources)
        ):
            raise SemanticInferenceError(
                "semantic batch context is unavailable or inconsistent",
                reason=SemanticFailureReason.CONTEXT,
            )
        if self._telemetry is None or not self._telemetry.enabled:
            return await self._request(sources)
        with self._telemetry.span(
            "gateway.semantic.observe", call_id=first.call_id, turn_id=first.turn_id,
            agent_name=self._agent_name, agent_version=self._agent_version,
            schema_version=OBSERVATION_SCHEMA_VERSION, checkpoint=first.checkpoint,
        ) as span:
            span.set_attribute("surecall.inference.episodes", len(sources))
            return await self._request(sources, span)

    async def _request(
        self, sources: tuple[ObservationInput, ...], span: Span | None = None
    ) -> tuple[ObservationResult, ...]:
        source = sources[0]
        if source.purpose == "routine" and not source.context_available:
            raise SemanticInferenceError(
                "conversation context is unavailable", reason=SemanticFailureReason.CONTEXT
            )
        aliases = _event_aliases(source.conversation)

        def short(identifiers: tuple[str, ...]) -> list[str]:
            return list(dict.fromkeys(aliases.get(item, item) for item in identifiers))

        payload = {
            "purpose": source.purpose,
            "context_available": source.context_available,
            "conversation": [
                {**entry.payload(), "event_ids": short(entry.event_ids)}
                for entry in source.conversation
            ],
            "fresh_episodes": [
                {
                    "turn_id": item.turn_id, "event_ids": short(item.transcript_event_ids),
                    "caller_utterance": item.utterance, "expected_response": item.expected_answer,
                    "checkpoint": item.checkpoint, "question_sequence": item.question_sequence,
                    "generation": item.generation, "workflow_revision": item.workflow_revision,
                    "issue_revision": item.issue_revision,
                    "request_revision": item.request_revision,
                }
                for item in sources
            ],
        }
        if source.event_driven:
            payload["event_driven"] = True
            payload["workflow_context"] = (
                asdict(source.workflow_context) if source.workflow_context is not None else None
            )
            payload["private_reference_address"] = (
                {
                    "street_number": source.reference_address.street_number,
                    "street_name": source.reference_address.street_name,
                    "city": source.reference_address.city,
                } if source.reference_address else None
            )
            payload["reference_orders"] = (
                [
                    {
                        "order_id": order.order_id, "description": order.description,
                        "created": (
                            order.created_at.date().isoformat() if order.created_at else None
                        ),
                    }
                    for order in source.reference_orders
                ] if source.reference_orders is not None else None
            )
            payload["current_issue_description"] = source.current_issue_description
        model_input = json.dumps(payload, ensure_ascii=False)
        if span is not None:
            span.set_attribute("surecall.inference.purpose", source.purpose)
            span.set_attribute("gen_ai.request.reasoning_effort", self._reasoning_effort)
        queued_at = time.monotonic()
        capacity_wait_ms: float | None = None
        capacity_outcome = "error"
        request_started_at: float | None = None
        try:
            async with asyncio.timeout(self._timeout), self._semaphore:
                capacity_wait_ms = (time.monotonic() - queued_at) * 1000
                capacity_outcome = "acquired"
                request_started_at = time.monotonic()
                logger.debug(
                    "Semantic model request started: call=%s turn=%s checkpoint=%s purpose=%s "
                    "episodes=%d generation=%d workflow_revision=%d issue_revision=%d "
                    "agent=%s version=%s reasoning_effort=%s",
                    source.call_id,
                    source.turn_id,
                    source.checkpoint or "unknown",
                    source.purpose,
                    len(sources),
                    source.generation,
                    source.workflow_revision,
                    source.issue_revision,
                    self._agent_name,
                    self._agent_version,
                    self._reasoning_effort,
                )
                request_headers: dict[str, str] = {}
                TraceContextTextMapPropagator().inject(request_headers)
                response = await self._client.responses.create(
                    input=model_input,
                    store=False,
                    max_output_tokens=4096,
                    extra_headers=request_headers,
                    extra_body={
                        "agent_reference": {
                            "type": "agent_reference",
                            "name": self._agent_name,
                            "version": self._agent_version,
                        }
                    },
                )
        except TimeoutError:
            if request_started_at is None:
                capacity_outcome = "timeout"
            raise SemanticInferenceError(
                "Semantic inference timed out", reason=SemanticFailureReason.TIMEOUT
            ) from None
        except asyncio.CancelledError:
            if request_started_at is None:
                capacity_outcome = "cancelled"
            raise
        except APIError as error:
            logger.warning(
                "Semantic model request failed: call=%s turn=%s error_type=%s "
                "status=%s code=%s param=%s",
                source.call_id,
                source.turn_id,
                type(error).__name__,
                error.status_code if isinstance(error, APIStatusError) else None,
                error.code,
                error.param,
            )
            raise SemanticInferenceError(
                "Semantic inference service request failed", reason=SemanticFailureReason.TRANSPORT
            ) from None
        finally:
            if capacity_wait_ms is None:
                capacity_wait_ms = (time.monotonic() - queued_at) * 1000
            request_ms = (
                (time.monotonic() - request_started_at) * 1000
                if request_started_at is not None
                else None
            )
            if span is not None:
                span.set_attributes(
                    {
                        "surecall.inference.capacity_wait_ms": capacity_wait_ms,
                        "surecall.inference.capacity_wait_outcome": capacity_outcome,
                        "surecall.inference.request_started": request_started_at is not None,
                    }
                )
                if request_ms is not None:
                    span.set_attribute("surecall.inference.request_ms", request_ms)
            logger.debug(
                "Semantic capacity wait: call=%s turn=%s outcome=%s wait_ms=%.1f "
                "request_started=%s request_ms=%s",
                source.call_id,
                source.turn_id,
                capacity_outcome,
                capacity_wait_ms,
                request_started_at is not None,
                request_ms,
            )
        logger.debug(
            "Semantic model response received: call=%s turn=%s purpose=%s response=%s status=%s",
            source.call_id, source.turn_id, source.purpose, response.id, response.status,
        )
        if span is not None:
            span.set_attribute("gen_ai.response.id", response.id)
        usage = response.usage
        if usage is not None:
            cached = usage.input_tokens_details.cached_tokens
            reasoning_tokens = usage.output_tokens_details.reasoning_tokens
            logger.debug(
                "Semantic inference usage: call=%s turn=%s input=%d cached_input=%d output=%d "
                "reasoning=%s",
                source.call_id,
                source.turn_id,
                usage.input_tokens,
                cached,
                usage.output_tokens,
                reasoning_tokens,
            )
            if span is not None:
                span.set_attributes(
                    {
                        "gen_ai.usage.input_tokens": usage.input_tokens,
                        "gen_ai.usage.cache_read.input_tokens": cached,
                        "gen_ai.usage.output_tokens": usage.output_tokens,
                    }
                )
                if reasoning_tokens is not None:
                    span.set_attribute("surecall.inference.reasoning_tokens", reasoning_tokens)
        if response.status != "completed":
            raise SemanticInferenceError(
                "Semantic inference response was not completed",
                reason=SemanticFailureReason.RESPONSE,
            )
        for item in response.output:
            if item.type == "message" and any(part.type == "refusal" for part in item.content):
                raise SemanticInferenceError(
                    "Semantic inference was refused", reason=SemanticFailureReason.RESPONSE
                )
        if len(response.output_text) > 32768:
            raise SemanticInferenceError(
                "Semantic inference response exceeded limit", reason=SemanticFailureReason.RESPONSE
            )
        try:
            data = json.loads(response.output_text)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise SemanticInferenceError(
                "Semantic inference response was invalid", reason=SemanticFailureReason.RESPONSE
            ) from None
        items = data.get("observations") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise SemanticInferenceError(
                "Semantic batch response was invalid", reason=SemanticFailureReason.RESPONSE
            )
        items = [
            _with_native_event_ids(_with_unquoted_evidence(item), source.conversation, aliases)
            for item in items
        ]
        try:
            by_id = {}
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("turn_id"), str):
                    raise SemanticInferenceError(
                        "Semantic batch episode was invalid", reason=SemanticFailureReason.COVERAGE
                    )
                if item["turn_id"] in by_id:
                    raise SemanticInferenceError(
                        "Semantic batch episode was duplicated",
                        reason=SemanticFailureReason.COVERAGE,
                    )
                by_id[item["turn_id"]] = item
            if set(by_id) != {item.turn_id for item in sources} or set(data) != {"observations"}:
                raise SemanticInferenceError(
                    "Semantic batch coverage was invalid", reason=SemanticFailureReason.COVERAGE
                )
            return tuple(self._validate(item, by_id[item.turn_id]) for item in sources)
        except SemanticInferenceError as error:
            hazards = tuple(
                ObservationResult(item, None, next(
                    (
                        candidate["safety_evidence"] for candidate in items
                        if isinstance(candidate, dict) and candidate.get("turn_id") == item.turn_id
                        and candidate.get("safety") == "danger"
                        and isinstance(candidate.get("safety_evidence"), str)
                        and candidate["safety_evidence"].strip()
                        and candidate["safety_evidence"] in item.utterance
                    ), None,
                ))
                for item in sources
            )
            if any(item.hazard_evidence is not None for item in hazards):
                logger.warning(
                    "Invalid semantic batch retained quoted danger evidence: call=%s turn=%s "
                    "purpose=%s reason=%s",
                    source.call_id, source.turn_id, source.purpose, error.reason,
                )
                return hazards
            raise

    def _validate(self, source: ObservationInput, data: dict[str, object]) -> ObservationResult:
        evidence = data.get("safety_evidence")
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
            episode = EpisodeObservation.model_validate(data)
            observation = SemanticObservation.model_validate(
                episode.model_dump(exclude={
                    "turn_id", "question_event_ids", "close_basis", "close_evidence",
                    "answer_event_ids",
                })
            )
        except ValidationError:
            if hazard_evidence is not None:
                return ObservationResult(source, None, hazard_evidence)
            raise SemanticInferenceError(
                "Semantic inference response was invalid", reason=SemanticFailureReason.RESPONSE
            ) from None
        if observation.issue_description is not None and (
            not observation.issue_description.strip() or len(observation.issue_description) > 512
        ):
            if hazard_evidence is not None:
                return ObservationResult(source, None, hazard_evidence)
            raise SemanticInferenceError(
                "Semantic issue description was invalid", reason=SemanticFailureReason.EVIDENCE
            )
        if observation.order_selection is not None and (
            not observation.order_selection.strip()
            or len(observation.order_selection) > 100
            or observation.order_selection not in source.utterance
        ):
            if hazard_evidence is not None:
                return ObservationResult(source, None, hazard_evidence)
            raise SemanticInferenceError(
                "Semantic order selection was not quoted by the caller",
                reason=SemanticFailureReason.EVIDENCE,
            )
        observation = _without_replayed_addresses(source, observation)
        for facts, limit in (
            (observation.street_number, 20),
            (observation.street_name, 80),
            (observation.city, 80),
        ):
            if len(facts) > 8:
                if hazard_evidence is not None:
                    return ObservationResult(source, None, hazard_evidence)
                raise SemanticInferenceError(
                    "Semantic address observations exceeded limit",
                    reason=SemanticFailureReason.EVIDENCE,
                )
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
                    raise SemanticInferenceError(
                        "Semantic address evidence was invalid",
                        reason=SemanticFailureReason.EVIDENCE,
                    )
        if observation.safety != "unknown" and (
            not observation.safety_evidence
            or not observation.safety_evidence.strip()
            or observation.safety_evidence not in source.utterance
        ):
            raise SemanticInferenceError(
                "Semantic safety evidence was invalid", reason=SemanticFailureReason.EVIDENCE
            )
        questions = episode.question_event_ids
        answer_entries: list[ConversationEntry] = []
        caller = next(
            (entry for entry in source.conversation
             if entry.role == "caller" and entry.turn_id == source.turn_id), None
        )
        if source.event_driven:
            entries = [
                entry for entry in source.conversation
                if entry.role == "caller"
                and set(entry.event_ids) & set(source.transcript_event_ids)
            ]
            if (
                tuple(identifier for entry in entries for identifier in entry.event_ids)
                != source.transcript_event_ids
                or "".join(entry.text for entry in entries) != source.utterance
                or observation.consecutive_off_topic_turns is None
            ):
                raise SemanticInferenceError(
                    "Native checkpoint evidence was invalid",
                    reason=SemanticFailureReason.CALLER_PROVENANCE,
                )
            answer_ids = episode.answer_event_ids
            answer_entries = [
                entry for entry in entries if set(answer_ids) & set(entry.event_ids)
            ]
            if (
                len(answer_ids) != len(set(answer_ids))
                or any(identifier not in source.transcript_event_ids for identifier in answer_ids)
                or (answer_ids and set(answer_ids) != {
                    identifier for entry in answer_entries for identifier in entry.event_ids
                })
                or (not answer_ids and (
                    questions or observation.review_decision is not None
                    or observation.sms_decision is not None
                    or (source.expected_answer == "safety" and observation.safety == "no_danger")
                ))
            ):
                raise SemanticInferenceError(
                    "Native answer provenance was invalid",
                    reason=SemanticFailureReason.CALLER_PROVENANCE,
                )
            caller = ConversationEntry(
                "caller", source.turn_id, source.transcript_event_ids, source.utterance,
                source.generation, source.workflow_revision, source.issue_revision,
                (answer_entries or entries)[0].start_ms,
                (answer_entries or entries)[-1].end_ms,
            )
        if source.conversation and caller is None:
            raise SemanticInferenceError(
                "Semantic fresh caller episode was missing",
                reason=SemanticFailureReason.CALLER_PROVENANCE,
            )
        if caller is not None and (
            caller.event_ids != source.transcript_event_ids or caller.text != source.utterance
            or caller.generation != source.generation
            or caller.workflow_revision != source.workflow_revision
            or caller.issue_revision != source.issue_revision
        ):
            raise SemanticInferenceError(
                "Semantic caller context provenance was invalid",
                reason=SemanticFailureReason.CALLER_PROVENANCE,
            )
        question_entries = [
            entry for entry in source.conversation
            if entry.role == "assistant" and set(questions) & set(entry.event_ids)
        ]
        if questions and (
            len(questions) > 256 or len(set(questions)) != len(questions)
            or caller is None or caller.start_ms is None
            or not set(questions) <= {
                identifier for entry in question_entries for identifier in entry.event_ids
            }
            or any(
                entry.generation != source.generation
                or entry.issue_revision != source.issue_revision
                or entry.workflow_revision > source.workflow_revision
                or entry.workflow_revision < source.request_revision
                or entry.end_ms is None or entry.end_ms >= caller.start_ms
                for entry in question_entries
            )
        ):
            logger.debug(
                "Semantic question provenance rejected: call=%s turn=%s question_count=%d "
                "matched_question_ids=%d caller_start_ms=%s latest_question_end_ms=%s",
                source.call_id, source.turn_id, len(questions),
                len({identifier for entry in question_entries for identifier in entry.event_ids}),
                caller.start_ms if caller is not None else None,
                max(
                    (entry.end_ms for entry in question_entries if entry.end_ms is not None),
                    default=None,
                ),
            )
            raise SemanticInferenceError(
                "Semantic question provenance was invalid",
                reason=SemanticFailureReason.QUESTION_PROVENANCE,
            )
        if episode.close_basis is not None and (
            observation.close_decision is None
            or not episode.close_evidence
            or not _closing_quote_is_grounded(episode.close_evidence, source.utterance)
            or (episode.close_basis == "question" and not questions)
        ):
            raise SemanticInferenceError(
                "Semantic closing evidence was invalid",
                reason=SemanticFailureReason.CLOSING_PROVENANCE,
            )
        if observation.close_decision == "finish" and episode.close_basis is None:
            raise SemanticInferenceError(
                "Semantic closing basis was unavailable",
                reason=SemanticFailureReason.CLOSING_PROVENANCE,
            )
        if source.event_driven:
            observation = self._ground_checkpoint(source, observation)
        return ObservationResult(
            source=source, observation=observation, hazard_evidence=hazard_evidence,
            question_event_ids=tuple(questions), close_basis=episode.close_basis,
            close_evidence=episode.close_evidence,
            question_end_ms=max(
                (entry.end_ms for entry in question_entries if entry.end_ms is not None),
                default=None,
            ),
            answer_start_ms=answer_entries[0].start_ms if answer_entries else None,
            answer_end_ms=answer_entries[-1].end_ms if answer_entries else None,
        )

    @staticmethod
    def _ground_checkpoint(
        source: ObservationInput, observation: SemanticObservation
    ) -> SemanticObservation:
        updates: dict[str, object] = {}
        for name in ("street_number", "street_name", "city"):
            facts = getattr(observation, name)
            grounded = []
            for fact in facts:
                if fact.state == "provided":
                    if fact.match == "matched":
                        reference = source.reference_address
                        value = getattr(reference, name) if reference is not None else ""
                        if not value:
                            raise SemanticInferenceError(
                                "Address match has no private reference",
                                reason=SemanticFailureReason.EVIDENCE,
                            )
                        fact = fact.model_copy(update={"value": value})
                    else:
                        fact = fact.model_copy(update={"state": "uncertain"})
                grounded.append(fact)
            updates[name] = grounded
        known = {order.order_id for order in source.reference_orders or ()}
        selected, duplicates = observation.selected_order_id, observation.duplicate_order_ids
        if (
            (selected is not None and (
                selected not in known or observation.order_selection is None
            ))
            or (duplicates is not None and (
                source.reference_orders is None
                or len(duplicates) != len(set(duplicates))
                or any(identifier not in known for identifier in duplicates)
            ))
        ):
            raise SemanticInferenceError(
                "Checkpoint order comparison was invalid",
                reason=SemanticFailureReason.EVIDENCE,
            )
        if selected is not None:
            updates["order_selection"] = selected
        return observation.model_copy(update=updates)


@asynccontextmanager
async def project_interpreter(
    project: AIProjectClient,
    *,
    agent_name: str,
    agent_version: str,
    telemetry: GatewayTelemetry | None = None,
    reasoning_effort: ReasoningEffort = "low",
) -> AsyncIterator[SemanticInterpreter]:
    agent = await project.agents.get_version(
        agent_name=agent_name, agent_version=agent_version,
    )
    definition = agent.definition
    published_effort = (
        definition.reasoning.effort
        if isinstance(definition, PromptAgentDefinition) and definition.reasoning is not None
        else None
    )
    if published_effort != reasoning_effort:
        raise ValueError(
            f"Observer {agent_name} version {agent_version} published reasoning effort "
            f"{published_effort!r} does not match FOUNDRY_POLICY_REASONING_EFFORT="
            f"{reasoning_effort}. Publish semantic_reasoning_effort through Terraform "
            "and update FOUNDRY_POLICY_AGENT_VERSION."
        )
    async with project.get_openai_client(max_retries=0) as client:
        yield SemanticInterpreter(
            client,
            agent_name=agent_name,
            agent_version=agent_version,
            telemetry=telemetry,
            reasoning_effort=reasoning_effort,
        )
