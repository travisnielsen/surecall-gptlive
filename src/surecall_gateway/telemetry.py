from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from azure.monitor.opentelemetry.exporter import AzureMonitorTraceExporter
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, Status, StatusCode, Tracer

SCHEMA_VERSION = "gateway-telemetry/v1"

_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")
_SAFE_SPAN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_CALL_ID = re.compile(r"^[0-9a-f]{16}$")
_TURN_ID = re.compile(r"^(?:turn-[1-9][0-9]{0,7}|checkpoint-[0-9a-f]{24})$")
_OUTCOMES = frozenset({"success", "error", "cancelled", "timeout", "not_found", "pending"})
_CHECKPOINTS = frozenset(
    {"intent", "address", "description", "safety", "review", "sms", "order", "close", "handoff"}
)


def _safe_version(value: str | None, attribute: str) -> str | None:
    if value is None:
        return None
    if not _SAFE_TOKEN.fullmatch(value):
        raise ValueError(f"{attribute} must be a bounded opaque version token")
    return value


# Follows the call into every task it starts.
_CALL_SCOPE: ContextVar[tuple[GatewayTelemetry, str | None] | None] = ContextVar(
    "surecall_call_scope", default=None
)


@contextmanager
def scoped_span(
    name: str, *, delegation_id: str | None = None, directive: str | None = None
) -> Iterator[Span]:
    """Record a span within the current call; a no-op outside one."""
    scope = _CALL_SCOPE.get()
    if scope is None:
        yield trace.INVALID_SPAN
        return
    with scope[0].span(name) as span:
        # Provider values are omitted rather than failing the call.
        if delegation_id is not None and _SAFE_TOKEN.fullmatch(delegation_id):
            span.set_attribute("surecall.delegation.id", delegation_id)
        if directive is not None and _SAFE_TOKEN.fullmatch(directive):
            span.set_attribute("surecall.directive", directive)
        yield span


class GatewayTelemetry:
    """Lifecycle owner for gateway-only OpenTelemetry spans."""

    def __init__(
        self,
        tracer: Tracer | None = None,
        *,
        provider: TracerProvider | None = None,
    ) -> None:
        self._tracer = tracer
        self._provider = provider
        self._shutdown = False
        self._shutdown_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self._tracer is not None

    @contextmanager
    def call(self, *, call_id: str, conversation_id: object) -> Iterator[Span]:
        """Root one trace for a call and tag its spans with the Live session ID."""
        if not isinstance(conversation_id, str) or not _SAFE_TOKEN.fullmatch(conversation_id):
            conversation_id = None
        token = _CALL_SCOPE.set((self, conversation_id))
        try:
            with self.span("gateway.call", call_id=call_id) as span:
                yield span
        finally:
            _CALL_SCOPE.reset(token)

    @contextmanager
    def span(
        self,
        name: str,
        *,
        call_id: str | None = None,
        turn_id: str | None = None,
        turn_index: int | None = None,
        outcome: str | None = None,
        agent_name: str | None = None,
        agent_version: str | None = None,
        model_version: str | None = None,
        schema_version: str = SCHEMA_VERSION,
        checkpoint: str | None = None,
        question_sequence: int | None = None,
    ) -> Iterator[Span]:
        if not _SAFE_SPAN_NAME.fullmatch(name):
            raise ValueError("span name must be a bounded telemetry name")
        if outcome is not None and outcome not in _OUTCOMES:
            raise ValueError(f"outcome must be one of {sorted(_OUTCOMES)}")
        if turn_index is not None and (isinstance(turn_index, bool) or turn_index < 0):
            raise ValueError("turn_index must be a non-negative integer")
        if call_id is not None and not _CALL_ID.fullmatch(call_id):
            raise ValueError("call_id must be a generated diagnostic ID")
        if turn_id is not None and not _TURN_ID.fullmatch(turn_id):
            raise ValueError("turn_id must be a generated turn ID")
        if checkpoint is not None and checkpoint not in _CHECKPOINTS:
            raise ValueError("checkpoint must be a known workflow checkpoint")
        if question_sequence is not None and (
            type(question_sequence) is not int or question_sequence < 0
        ):
            raise ValueError("question_sequence must be a non-negative integer")

        if self._tracer is None:
            yield trace.INVALID_SPAN
            return

        started = time.perf_counter()
        schema_token = _safe_version(schema_version, "schema_version")
        attributes: dict[str, str | int | float] = {
            "surecall.schema.version": schema_token or SCHEMA_VERSION
        }
        if call_id is not None:
            attributes["surecall.call.id"] = call_id
        scope = _CALL_SCOPE.get()
        if scope is not None and scope[1] is not None:
            attributes["gen_ai.conversation.id"] = scope[1]
        if turn_id is not None:
            attributes["surecall.turn.id"] = turn_id
        if turn_index is not None:
            attributes["surecall.turn.index"] = turn_index
        if checkpoint is not None:
            attributes["surecall.checkpoint"] = checkpoint
        if question_sequence is not None:
            attributes["surecall.question.sequence_ms"] = question_sequence
        if outcome is not None:
            attributes["surecall.outcome"] = outcome
        if agent_name is not None:
            agent_name_token = _safe_version(agent_name, "agent_name")
            if agent_name_token is not None:
                attributes["surecall.agent.name"] = agent_name_token
        if agent_version is not None:
            agent_version_token = _safe_version(agent_version, "agent_version")
            if agent_version_token is not None:
                attributes["surecall.agent.version"] = agent_version_token
        if model_version is not None:
            model_version_token = _safe_version(model_version, "model_version")
            if model_version_token is not None:
                attributes["surecall.model.version"] = model_version_token

        with self._tracer.start_as_current_span(
            name,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            span.set_attributes(attributes)
            try:
                yield span
            except asyncio.CancelledError:
                span.set_attribute("surecall.outcome", "cancelled")
                raise
            except BaseException:
                span.set_attribute("surecall.outcome", "error")
                span.set_status(Status(StatusCode.ERROR))
                raise
            else:
                span.set_attribute("surecall.outcome", outcome or "success")
                if outcome in {"error", "timeout"}:
                    span.set_status(Status(StatusCode.ERROR))
            finally:
                elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
                span.set_attribute("surecall.latency_ms", elapsed_ms)

    def shutdown(self) -> None:
        """Shutdown an owned provider once; never affect an external global provider."""
        with self._shutdown_lock:
            if self._shutdown:
                return
            self._shutdown = True
        if self._provider is not None:
            self._provider.shutdown()


def create_gateway_telemetry(
    connection_string: str | None,
    *,
    provider: TracerProvider | None = None,
) -> GatewayTelemetry:
    """Create gateway tracing without installing a global provider or auto-instrumentation."""
    if connection_string is None or not connection_string.strip():
        return GatewayTelemetry()

    if provider is None:
        provider = TracerProvider(resource=Resource.create({"service.name": "surecall-gateway"}))
        exporter = AzureMonitorTraceExporter.from_connection_string(
            connection_string.strip(),
            disable_offline_storage=True,
            # The exporter otherwise reads the resource from the unset global provider.
            tracer_provider=provider,
        )
        provider.add_span_processor(BatchSpanProcessor(exporter))
        owns_provider = True
    else:
        owns_provider = False

    # A caller-provided provider may itself be shared. It remains external and is not
    # installed globally or shut down by this helper.
    return GatewayTelemetry(
        provider.get_tracer("surecall.gateway"),
        provider=provider if owns_provider else None,
    )
