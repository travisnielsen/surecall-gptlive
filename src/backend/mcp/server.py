from __future__ import annotations

import ipaddress
import logging

from mcp.server.fastmcp import FastMCP
from opentelemetry.trace import Tracer

from ..core.table_store import TableStore, Unavailable
from ..diagnostics import debug_event, tool_metadata
from ..diagnostics import logger as diagnostics_logger

logger = logging.getLogger("app.mcp.server")


def create_server(
    store: TableStore, tracer: Tracer | None = None, *, authorizer: object | None
) -> FastMCP:
    server = FastMCP("backend", host="0.0.0.0", stateless_http=True, json_response=True)

    def log_tool(name: str) -> None:
        if not diagnostics_logger.isEnabledFor(logging.DEBUG):
            return
        context = server.get_context().request_context
        metadata = context.meta.model_extra if context.meta else None
        request = context.request
        debug_event(
            "mcp_tool",
            diagnostic_id=getattr(request.state, "diagnostic_id", None) if request else None,
            operation=name,
            metadata=tool_metadata(metadata or {}),
        )

    def gateway_lookup_authorized() -> bool:
        request = server.get_context().request_context.request
        if request is None:
            return False
        if authorizer is None:
            try:
                loopback = bool(
                    request.client and ipaddress.ip_address(request.client.host).is_loopback
                )
            except (AttributeError, ValueError):
                return False
            forwarded = any(
                header in request.headers
                for header in ("forwarded", "x-forwarded-for", "x-forwarded-proto", "x-real-ip")
            )
            return loopback and not forwarded
        authorize_gateway = getattr(authorizer, "authorize_gateway", None)
        if not callable(authorize_gateway):
            return False
        return authorize_gateway(request.headers.get("authorization", "")) == 200

    @server.tool(structured_output=True)
    def lookup_caller_greeting(caller_phone: str) -> dict[str, str]:
        """Return only the greeting name for a uniquely matched gateway caller."""
        log_tool("lookup_caller_greeting")
        if not gateway_lookup_authorized():
            logger.warning("MCP caller lookup blocked")
            return {"outcome": "blocked"}
        try:
            result = store.lookup_caller_greeting(caller_phone)
        except (Unavailable, ValueError):
            result = {"outcome": "unavailable"}
        if tracer is not None:
            with tracer.start_as_current_span(
                "lookup_caller_greeting", record_exception=False, set_status_on_exception=False
            ) as span:
                span.set_attribute("app.outcome", result["outcome"])
        return result

    return server
