from __future__ import annotations

import ipaddress
import logging
from collections.abc import Callable
from typing import Any
from uuid import UUID

from mcp.server.fastmcp import FastMCP
from opentelemetry.trace import Tracer

from ..backend.table_store import Conflict, NotFound, TableStore, Unavailable
from ..diagnostics import debug_event, tool_metadata
from ..diagnostics import logger as diagnostics_logger

logger = logging.getLogger("surecall.mcp.server")


class CallContextUnavailable(Conflict):
    pass


class AddressVerificationRequired(Conflict):
    pass


def create_server(
    store: TableStore, tracer: Tracer | None = None, *, authorizer: object | None
) -> FastMCP:
    server = FastMCP(
        "surecall",
        instructions="A handoff request does not mean a call was transferred.",
        host="0.0.0.0",
        stateless_http=True,
        json_response=True,
    )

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

    def run(name: str, operation: Callable[[], Any]) -> dict[str, Any]:
        log_tool(name)
        if tracer is not None:
            with tracer.start_as_current_span(
                name, record_exception=False, set_status_on_exception=False
            ) as span:
                result = evaluate(operation)
                span.set_attribute("surecall.outcome", result["outcome"])
                if result.get("reason") in {
                    "call_context_unavailable",
                    "address_verification_required",
                }:
                    span.set_attribute("surecall.reason", result["reason"])
                if name == "report_hazard":
                    span.set_attribute("surecall.transfer", "not_attempted")
                return result
        return evaluate(operation)

    def evaluate(operation: Callable[[], Any]) -> dict[str, Any]:
        try:
            _require_trusted_call_context()
            result = operation()
            return {
                "outcome": "not_found" if result is None or result == [] else "confirmed",
                "result": result,
            }
        except CallContextUnavailable:
            logger.warning("MCP operation blocked: trusted call context unavailable")
            return {"outcome": "blocked", "reason": "call_context_unavailable"}
        except AddressVerificationRequired:
            logger.warning("MCP operation blocked: protected call gates are not enabled")
            return {"outcome": "blocked", "reason": "address_verification_required"}
        except NotFound:
            return {"outcome": "not_found"}
        except Conflict:
            return {"outcome": "blocked"}
        except (Unavailable, ValueError):
            return {"outcome": "unavailable"}

    def routine(operation: Callable[[], Any]) -> Any:
        store.require_routine()
        result = operation()
        store.require_routine()
        return result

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

    def _require_trusted_call_context() -> None:
        request = server.get_context().request_context.request
        if request is None or authorizer is None or not gateway_lookup_authorized():
            raise CallContextUnavailable("No authenticated gateway context")
        context_id = request.headers.get("x-surecall-call-context")
        provider_connection_id = request.headers.get("x-surecall-provider-connection-id")
        if not context_id or not provider_connection_id:
            raise CallContextUnavailable("No call context was supplied")
        try:
            store.validate_call_context(context_id, provider_connection_id)
        except (Conflict, NotFound, ValueError, Unavailable) as error:
            raise CallContextUnavailable("The call context is not active") from error

        # Legacy shared-session tools are not authorized by the call-bound address gate.
        raise AddressVerificationRequired("protected call gates are not enabled")

    @server.tool(structured_output=True)
    def check_connectivity() -> dict[str, str]:
        """Check MCP connectivity without accessing caller, session, or work-order data."""
        log_tool("check_connectivity")
        request = server.get_context().request_context.request
        correlation_id = request.headers.get("x-surecall-check-id") if request else None
        if correlation_id:
            try:
                parsed_id = UUID(correlation_id)
                if parsed_id.version != 4 or str(parsed_id) != correlation_id:
                    raise ValueError("Invalid connectivity correlation ID")
            except ValueError:
                logger.warning("Invalid MCP connectivity correlation ID")
            else:
                logger.info("MCP connectivity check executed: correlation_id=%s", correlation_id)
        if tracer is not None:
            with tracer.start_as_current_span("check_connectivity") as span:
                span.set_attribute("surecall.outcome", "confirmed")
        return {"outcome": "confirmed", "message": "SureCall backend connection is working."}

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
                span.set_attribute("surecall.outcome", result["outcome"])
        return result

    @server.tool(structured_output=True)
    def get_open_work_order(wo_id: str) -> dict[str, Any]:
        """Find a work order with its status, created and last-updated times and notes."""
        return run("lookup_order", lambda: routine(lambda: store.get_order(wo_id)))

    @server.tool(structured_output=True)
    def get_caller_history(caller_phone: str) -> dict[str, Any]:
        """Find a caller and open work orders."""
        return run("lookup_caller", lambda: routine(lambda: store.caller_history(caller_phone)))

    @server.tool(structured_output=True)
    def set_issue(caller_phone: str, unit: str, summary: str) -> dict[str, Any]:
        """Record a new or changed issue; it resets the required safety response."""
        return run("set_issue", lambda: store.set_issue(caller_phone, unit, summary))

    @server.tool(structured_output=True)
    def record_safety(issue_revision: int, safe: bool) -> dict[str, Any]:
        """Record the agent-reported answer to the safety question for the current issue."""
        return run("record_safety", lambda: store.record_safety(issue_revision, safe))

    @server.tool(structured_output=True)
    def report_hazard() -> dict[str, Any]:
        """Latch danger and request human attention; this does not transfer the call."""
        return run("report_hazard", store.report_hazard)

    @server.tool(structured_output=True)
    def create_work_order(issue_revision: int, safety_revision: int) -> dict[str, Any]:
        """Create or reconcile an order after the reported safety check."""
        return run("create_order", lambda: store.create_order(issue_revision, safety_revision))

    return server
