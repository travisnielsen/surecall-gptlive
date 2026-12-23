from __future__ import annotations

from azure.monitor.opentelemetry.exporter import AzureMonitorTraceExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Tracer


def azure_tracer(connection_string: str) -> Tracer:
    if not connection_string.strip():
        raise ValueError("Application Insights connection string is required")
    provider = TracerProvider()
    exporter = AzureMonitorTraceExporter.from_connection_string(
        connection_string, disable_offline_storage=True
    )
    provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider.get_tracer("surecall")
