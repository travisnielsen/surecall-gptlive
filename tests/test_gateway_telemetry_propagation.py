import unittest
from typing import cast

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from surecall_gateway.telemetry import GatewayTelemetry


class GatewayTelemetryPropagationTests(unittest.TestCase):
    def test_w3c_context_propagates_to_a_synthetic_downstream_span(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        telemetry = GatewayTelemetry(provider.get_tracer("test.gateway"))
        propagator = TraceContextTextMapPropagator()
        carrier: dict[str, str] = {}

        with telemetry.span(
            "gateway.semantic.observe",
            call_id="0123456789abcdef",
            turn_id="turn-1",
            agent_name="intake-agent",
            agent_version="7",
            schema_version="observation/v1",
        ) as gateway_span:
            propagator.inject(carrier)
            parent_context = propagator.extract(carrier)
            with provider.get_tracer("test.synthetic.downstream").start_as_current_span(
                "synthetic.agent.invoke",
                context=parent_context,
                record_exception=False,
                set_status_on_exception=False,
            ):
                pass

        spans = exporter.get_finished_spans()
        self.assertEqual(len(spans), 2)
        gateway, downstream = sorted(spans, key=lambda span: span.start_time)
        self.assertEqual(downstream.context.trace_id, gateway.context.trace_id)
        self.assertEqual(downstream.parent.span_id, gateway.context.span_id)
        self.assertEqual(gateway_span.get_span_context().span_id, gateway.context.span_id)
        traceparent = carrier["traceparent"].split("-")
        self.assertEqual(traceparent[:2], ["00", f"{gateway.context.trace_id:032x}"])
        self.assertEqual(traceparent[2], f"{gateway.context.span_id:016x}")
        self.assertEqual(int(traceparent[3], 16) & 1, 1)
        self.assertNotIn(
            "utterance",
            str(cast(dict[str, object], gateway.attributes)),
        )

        telemetry.shutdown()
        provider.shutdown()


if __name__ == "__main__":
    unittest.main()
