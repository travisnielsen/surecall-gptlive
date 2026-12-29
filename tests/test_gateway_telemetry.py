import asyncio
import unittest
from typing import cast
from unittest.mock import ANY, patch

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from surecall_gateway.telemetry import (
    GatewayTelemetry,
    create_gateway_telemetry,
    scoped_span,
)


class GatewayTelemetryTests(unittest.TestCase):
    def test_disabled_tracing_has_noop_span_behavior(self):
        telemetry = create_gateway_telemetry(None)

        self.assertFalse(telemetry.enabled)
        with telemetry.span("gateway.call", call_id="0123456789abcdef"):
            pass

        telemetry.shutdown()
        telemetry.shutdown()

    def test_span_contains_bounded_attributes_and_opaque_correlation(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        telemetry = GatewayTelemetry(provider.get_tracer("test.gateway"), provider=None)

        with telemetry.span(
            "gateway.turn",
            call_id="0123456789abcdef",
            turn_id="turn-456",
            turn_index=2,
            outcome="success",
            agent_name="delegation-agent",
            agent_version="2026-12",
            model_version="gpt-live-v1",
            checkpoint="safety",
            question_sequence=100,
        ):
            pass

        spans = exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        attributes = cast(dict[str, object], spans[0].attributes)
        self.assertEqual(attributes["surecall.call.id"], "0123456789abcdef")
        self.assertEqual(attributes["surecall.turn.id"], "turn-456")
        self.assertEqual(attributes["surecall.turn.index"], 2)
        self.assertEqual(attributes["surecall.outcome"], "success")
        self.assertEqual(attributes["surecall.agent.name"], "delegation-agent")
        self.assertEqual(attributes["surecall.agent.version"], "2026-12")
        self.assertEqual(attributes["surecall.model.version"], "gpt-live-v1")
        self.assertEqual(attributes["surecall.checkpoint"], "safety")
        self.assertEqual(attributes["surecall.question.sequence_ms"], 100)
        self.assertEqual(attributes["surecall.schema.version"], "gateway-telemetry/v1")
        self.assertIsInstance(attributes["surecall.latency_ms"], float)
        provider.shutdown()

    def test_call_scope_links_spans_across_tasks_in_one_trace(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        telemetry = GatewayTelemetry(provider.get_tracer("test.gateway"))

        async def call() -> None:
            async def delegation() -> None:
                with scoped_span("gateway.delegation", delegation_id="item_1"):
                    with telemetry.span(
                        "gateway.semantic.observe",
                        turn_id="checkpoint-" + "a" * 24,
                    ):
                        pass

            with telemetry.call(call_id="0123456789abcdef", conversation_id="live_ABC"):
                await asyncio.create_task(delegation())
            with scoped_span("gateway.directive"):
                pass

        asyncio.run(call())

        spans = {span.name: span for span in exporter.get_finished_spans()}
        self.assertEqual(
            set(spans), {"gateway.call", "gateway.delegation", "gateway.semantic.observe"}
        )
        self.assertEqual(len({span.context.trace_id for span in spans.values()}), 1)
        for span in spans.values():
            self.assertEqual(
                cast(dict[str, object], span.attributes)["gen_ai.conversation.id"], "live_ABC"
            )
        provider.shutdown()

    def test_checkpoint_cannot_contain_caller_data(self):
        telemetry = GatewayTelemetry()
        with self.assertRaises(ValueError):
            with telemetry.span("gateway.semantic.observe", checkpoint="100 Oak Street"):
                pass

    def test_exception_sets_error_without_recording_exception_details(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        telemetry = GatewayTelemetry(provider.get_tracer("test.gateway"))

        with self.assertRaisesRegex(RuntimeError, "secret"):
            with telemetry.span("gateway.inference", call_id="0123456789abcdef"):
                raise RuntimeError("secret")

        span = exporter.get_finished_spans()[0]
        attributes = cast(dict[str, object], span.attributes)
        self.assertEqual(attributes["surecall.outcome"], "error")
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertFalse(span.events)
        provider.shutdown()

    def test_caller_supplied_identifier_is_not_accepted(self):
        telemetry = GatewayTelemetry()
        with self.assertRaises(ValueError):
            with telemetry.span("gateway.call", call_id="+15551234567"):
                pass

    def test_shutdown_is_idempotent_for_owned_provider(self):
        provider = TracerProvider()
        telemetry = GatewayTelemetry(provider=provider)

        with patch.object(provider, "shutdown", wraps=provider.shutdown) as shutdown:
            telemetry.shutdown()
            telemetry.shutdown()

        self.assertEqual(shutdown.call_count, 1)

    def test_configured_exporter_is_single_and_keeps_attributes_minimal(self):
        exporter = InMemorySpanExporter()
        connection_string = "InstrumentationKey=synthetic"
        with patch(
            "surecall_gateway.telemetry.AzureMonitorTraceExporter.from_connection_string",
            return_value=exporter,
        ) as make_exporter:
            telemetry = create_gateway_telemetry(connection_string)
            with telemetry.span(
                "gateway.semantic.observe",
                call_id="0123456789abcdef",
                turn_id="turn-1",
                agent_name="intake-agent",
                agent_version="7",
            ):
                pass
            telemetry.shutdown()

        make_exporter.assert_called_once_with(
            connection_string, disable_offline_storage=True, tracer_provider=ANY
        )
        spans = exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        attributes = cast(dict[str, object], spans[0].attributes)
        self.assertEqual(
            set(attributes),
            {
                "surecall.schema.version",
                "surecall.call.id",
                "surecall.turn.id",
                "surecall.agent.name",
                "surecall.agent.version",
                "surecall.outcome",
                "surecall.latency_ms",
            },
        )


if __name__ == "__main__":
    unittest.main()
