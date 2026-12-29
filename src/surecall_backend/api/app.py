from __future__ import annotations

import ipaddress
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from azure.data.tables import TableClient, TableServiceClient
from azure.identity import ManagedIdentityCredential
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from opentelemetry.trace import Tracer, get_current_span
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, ConfigDict, Field
from pydantic.types import UUID4
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from ..auth import Authorizer, EntraAuthorizer
from ..backend.address import Address
from ..backend.table_store import Conflict, DemoError, NotFound, TableStore, Unavailable
from ..diagnostics import configure_logging, debug_event, logger, request_metadata
from ..mcp.server import create_server
from ..telemetry import azure_tracer


class CallerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    callerPhone: str
    unit: str
    caller: str
    streetName: str | None = Field(default=None, max_length=80)
    streetNumber: str | None = Field(default=None, max_length=20)
    addressHelp: str | None = Field(default=None, max_length=120)
    zipCode: str | None = Field(default=None, max_length=20)
    provinceCode: str | None = Field(default=None, max_length=20)
    province: str | None = Field(default=None, max_length=80)
    municipalityCode: str | None = Field(default=None, max_length=20)
    municipality: str | None = Field(default=None, max_length=80)


class SessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    minutes: int = Field(default=15, ge=1, le=60)


class CallContextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    callerPhone: str
    idempotencyKey: UUID4
    providerConnectionId: str = Field(min_length=1, max_length=512)


class CallContextCloseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    callContextId: UUID4
    providerConnectionId: str = Field(min_length=1, max_length=512)


class CallAddressInput(CallContextCloseInput):
    revision: int = Field(strict=True, ge=1)
    streetNumber: str = Field(default="", max_length=20)
    streetName: str = Field(default="", max_length=80)
    city: str = Field(default="", max_length=80)


class CallStatusInput(CallContextCloseInput):
    revision: int = Field(strict=True, ge=1)


class BoundIssueInput(CallStatusInput):
    description: str = Field(min_length=1, max_length=512)


class BoundIssueRevisionInput(CallStatusInput):
    issueRevision: int = Field(strict=True, ge=1)


class BoundSequenceInput(BoundIssueRevisionInput):
    sequence: int = Field(strict=True, ge=0)


class BoundDuplicateInput(BoundIssueRevisionInput):
    snapshot: UUID4
    result: Literal["clear", "duplicate", "unknown"]


class BoundReviewInput(BoundIssueRevisionInput):
    reviewSequence: int = Field(strict=True, ge=0)
    approvalSequence: int = Field(strict=True, ge=0)


class BoundTextChoiceInput(BoundIssueRevisionInput):
    offerSequence: int = Field(strict=True, ge=0)
    decisionSequence: int = Field(strict=True, ge=0)
    accept: bool = Field(strict=True)


class OrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issue_revision: int = Field(ge=1)
    safety_revision: int = Field(ge=1)


class OperatorOrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    woId: str = Field(max_length=100)
    description: str = Field(max_length=512)
    status: str = Field(max_length=80)
    notes: str = Field(default="", max_length=512)


class OperatorOrderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(max_length=512)
    status: str = Field(max_length=80)
    notes: str | None = Field(default=None, max_length=512)


def create_app(
    store: TableStore,
    *,
    authorizer: Authorizer | None,
    tracer: Tracer | None = None,
    operator_config: dict[str, str] | None = None,
) -> FastAPI:
    logging.getLogger("azure").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    server = create_server(store, tracer, authorizer=authorizer)
    mcp_app = server.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        async with mcp_app.router.lifespan_context(mcp_app):
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    class Authentication(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
            if request.url.path in {"/health", "/ready"}:
                return await call_next(request)
            is_call_context = request.url.path.startswith("/api/call-context/")
            if (
                authorizer is not None
                and operator_config is not None
                and request.url.path in {"/operator", "/operator/operator.js", "/operator/config"}
            ):
                return await call_next(request)
            if authorizer is None:
                try:
                    loopback = bool(
                        request.client and ipaddress.ip_address(request.client.host).is_loopback
                    )
                except ValueError:
                    loopback = False
                forwarded = any(
                    header in request.headers
                    for header in ("forwarded", "x-forwarded-for", "x-forwarded-proto", "x-real-ip")
                )
                if not loopback or forwarded:
                    return JSONResponse({"detail": "Local access only"}, status_code=403)
                if is_call_context and (
                    request.url.hostname != "127.0.0.1"
                    or "origin" in request.headers
                    or "referer" in request.headers
                ):
                    return JSONResponse({"detail": "Local access only"}, status_code=403)
            else:
                header = request.headers.get("authorization", "")
                if is_call_context:
                    status = await run_in_threadpool(authorizer.authorize_gateway, header)
                else:
                    status = await run_in_threadpool(
                        authorizer.authorize, header, mcp=request.url.path.rstrip("/") == "/mcp"
                    )
                if status != 200:
                    if request.url.path.rstrip("/") == "/mcp":
                        debug_event("mcp_auth_rejected", status=status)
                    return JSONResponse(
                        {"detail": "Authentication or authorization failed"}, status_code=status
                    )
            is_mcp = request.url.path.rstrip("/") == "/mcp"
            if is_mcp and logger.isEnabledFor(logging.DEBUG):
                request.state.diagnostic_id = uuid4().hex
                debug_event(
                    "mcp_request",
                    diagnostic_id=request.state.diagnostic_id,
                    method=request.method,
                    **request_metadata(request.headers),
                )
            if is_call_context and tracer:
                context = TraceContextTextMapPropagator().extract(dict(request.headers))
                with tracer.start_as_current_span(
                    "call_context_request",
                    context=context,
                    record_exception=False,
                    set_status_on_exception=False,
                ) as span:
                    response = await call_next(request)
                    span.set_attribute("http.response.status_code", response.status_code)
                    return response
            if is_mcp and tracer:
                with tracer.start_as_current_span(
                    "mcp_request", record_exception=False, set_status_on_exception=False
                ) as span:
                    for header in (
                        "baggage",
                        "tracestate",
                        "mcp-session-id",
                        "x-ms-foundry-baggage",
                        "x-ms-conversation-id",
                        "x-ms-call-id",
                        "traceparent",
                        "x-ms-client-request-id",
                    ):
                        span.set_attribute(f"surecall.{header}.present", header in request.headers)
                    context = TraceContextTextMapPropagator().extract(dict(request.headers))
                    incoming = get_current_span(context).get_span_context()
                    span.set_attribute("surecall.traceparent.valid", incoming.is_valid)
                    response = await call_next(request)
                    span.set_attribute("http.response.status_code", response.status_code)
                    if logger.isEnabledFor(logging.DEBUG):
                        debug_event(
                            "mcp_response",
                            diagnostic_id=request.state.diagnostic_id,
                            status=response.status_code,
                        )
                    return response
            response = await call_next(request)
            if is_mcp and logger.isEnabledFor(logging.DEBUG):
                debug_event(
                    "mcp_response",
                    diagnostic_id=request.state.diagnostic_id,
                    status=response.status_code,
                )
            return response

    app.add_middleware(Authentication)

    @app.exception_handler(DemoError)
    async def handle_demo_error(_: Request, error: DemoError) -> JSONResponse:
        if isinstance(error, NotFound):
            status, detail = 404, "Record not found"
        elif isinstance(error, Conflict):
            status, detail = 409, "Operation conflicts with current state"
        else:
            status, detail = 503, "Storage unavailable or outcome unknown"
        return JSONResponse({"detail": detail}, status_code=status)

    @app.exception_handler(ValueError)
    async def handle_invalid(_: Request, __: ValueError) -> JSONResponse:
        return JSONResponse({"detail": "Invalid input"}, status_code=400)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/ready")
    def ready() -> dict[str, str]:
        store.check_ready()
        return {"status": "ready"}

    if operator_config is not None:
        web_dir = Path(__file__).resolve().parents[2] / "web"

        @app.get("/operator")
        def operator_page() -> FileResponse:
            return FileResponse(web_dir / "operator.html", headers={"Cache-Control": "no-store"})

        @app.get("/operator/operator.js")
        def operator_script() -> FileResponse:
            script = web_dir / "dist" / "operator.js"
            if not script.is_file():
                raise Unavailable("operator browser bundle is missing")
            return FileResponse(script, media_type="text/javascript")

        @app.get("/operator/config")
        def get_operator_config() -> JSONResponse:
            return JSONResponse(operator_config, headers={"Cache-Control": "no-store"})

    @app.post("/api/session/arm")
    def arm(payload: SessionInput) -> dict[str, object]:
        return store.arm(payload.minutes)

    @app.post("/api/call-context/open")
    def open_call_context(payload: CallContextInput) -> dict[str, object]:
        result = store.open_call_context(
            payload.callerPhone,
            str(payload.idempotencyKey),
            payload.providerConnectionId,
        )
        return {
            "callContextId": result["call_context_id"],
            "expires": result["expires"],
            "revision": result["revision"],
        }

    @app.post("/api/call-context/close")
    def close_call_context(payload: CallContextCloseInput) -> dict[str, object]:
        return store.close_call_context(str(payload.callContextId), payload.providerConnectionId)

    @app.post("/api/call-context/latch-hazard")
    def latch_call_hazard(payload: CallContextCloseInput) -> dict[str, object]:
        revision = store.latch_call_hazard(str(payload.callContextId), payload.providerConnectionId)
        return {"outcome": "latched", "revision": revision}

    @app.post("/api/call-context/reference-address")
    def reference_call_address(payload: CallStatusInput) -> dict[str, str]:
        return store.reference_call_address(
            str(payload.callContextId), payload.providerConnectionId, payload.revision
        )

    @app.post("/api/call-context/verify-address")
    def verify_call_address(payload: CallAddressInput) -> dict[str, object]:
        return store.verify_call_address(
            str(payload.callContextId),
            payload.providerConnectionId,
            payload.revision,
            Address(payload.streetNumber, payload.streetName, payload.city),
        )

    @app.post("/api/call-context/revoke-address")
    def revoke_call_address(payload: CallStatusInput) -> dict[str, object]:
        return store.revoke_call_address(
            str(payload.callContextId), payload.providerConnectionId, payload.revision
        )

    @app.post("/api/call-context/open-orders")
    def verified_open_orders(payload: CallStatusInput) -> list[dict[str, object]]:
        return store.verified_open_orders(
            str(payload.callContextId), payload.providerConnectionId, payload.revision
        )

    @app.post("/api/call-context/issue")
    def set_bound_issue(payload: BoundIssueInput) -> dict[str, int]:
        return store.set_bound_issue(
            str(payload.callContextId),
            payload.providerConnectionId,
            payload.revision,
            payload.description,
        )

    @app.post("/api/call-context/safety-question")
    def record_bound_question(payload: BoundSequenceInput) -> dict[str, int]:
        return store.record_bound_question(
            str(payload.callContextId),
            payload.providerConnectionId,
            payload.revision,
            payload.issueRevision,
            payload.sequence,
        )

    @app.post("/api/call-context/safety-clearance")
    def record_bound_safety_clearance(payload: BoundSequenceInput) -> dict[str, int]:
        return store.record_bound_safety_clearance(
            str(payload.callContextId),
            payload.providerConnectionId,
            payload.revision,
            payload.issueRevision,
            payload.sequence,
        )

    @app.post("/api/call-context/duplicate-snapshot")
    def snapshot_bound_duplicates(payload: BoundIssueRevisionInput) -> dict[str, object]:
        return store.snapshot_bound_duplicates(
            str(payload.callContextId),
            payload.providerConnectionId,
            payload.revision,
            payload.issueRevision,
        )

    @app.post("/api/call-context/duplicate-result")
    def record_bound_duplicate_result(payload: BoundDuplicateInput) -> dict[str, int]:
        return store.record_bound_duplicate_result(
            str(payload.callContextId),
            payload.providerConnectionId,
            payload.revision,
            payload.issueRevision,
            str(payload.snapshot),
            payload.result,
        )

    @app.post("/api/call-context/review")
    def record_bound_review(payload: BoundReviewInput) -> dict[str, int]:
        return store.record_bound_review(
            str(payload.callContextId),
            payload.providerConnectionId,
            payload.revision,
            payload.issueRevision,
            payload.reviewSequence,
            payload.approvalSequence,
        )

    @app.post("/api/call-context/text-choice")
    def record_bound_text_choice(payload: BoundTextChoiceInput) -> dict[str, int]:
        return store.record_bound_text_choice(
            str(payload.callContextId),
            payload.providerConnectionId,
            payload.revision,
            payload.issueRevision,
            payload.offerSequence,
            payload.decisionSequence,
            payload.accept,
        )

    @app.post("/api/call-context/create-order")
    def create_bound_order(payload: BoundIssueRevisionInput) -> dict[str, object]:
        return store.create_bound_order(
            str(payload.callContextId),
            payload.providerConnectionId,
            payload.revision,
            payload.issueRevision,
        )

    @app.post("/api/callers", status_code=201)
    def create_caller(payload: CallerInput) -> dict[str, object]:
        address = payload.model_dump(exclude={"callerPhone", "unit", "caller"}, exclude_none=True)
        return store.create_caller(payload.callerPhone, payload.unit, payload.caller, **address)

    @app.get("/api/callers")
    def list_callers() -> list[dict[str, object]]:
        return store.list_callers()

    @app.get("/api/callers/{phone}")
    def get_caller(phone: str) -> list[dict[str, object]]:
        return store.caller_history(phone)

    @app.put("/api/callers/{phone}")
    def update_caller(phone: str, payload: CallerInput) -> dict[str, str]:
        address = payload.model_dump(exclude={"callerPhone", "unit", "caller"}, exclude_none=True)
        return store.update_caller(
            phone, payload.callerPhone, payload.unit, payload.caller, **address
        )

    @app.delete("/api/callers/{phone}", status_code=204)
    def delete_caller(phone: str) -> Response:
        store.delete_caller(phone)
        return Response(status_code=204)

    @app.post("/api/callers/{phone}/work-orders", status_code=201)
    def create_operator_order(phone: str, payload: OperatorOrderInput) -> dict[str, object]:
        return store.create_operator_order(
            phone, payload.woId, payload.description, payload.status, payload.notes
        )

    @app.get("/api/work-orders")
    def list_orders() -> list[dict[str, object]]:
        return store.list_orders()

    @app.post("/api/work-orders")
    def create_order(payload: OrderInput) -> dict[str, object]:
        return store.create_order(payload.issue_revision, payload.safety_revision)

    @app.get("/api/work-orders/{order_id}")
    def get_order(order_id: str) -> dict[str, object]:
        result = store.get_operator_order(order_id)
        if result is None:
            raise NotFound("order not found")
        return result

    @app.put("/api/work-orders/{order_id}")
    def update_operator_order(order_id: str, payload: OperatorOrderUpdate) -> dict[str, object]:
        return store.update_operator_order(
            order_id, payload.description, payload.status, payload.notes
        )

    @app.delete("/api/work-orders/{order_id}", status_code=204)
    def delete_operator_order(order_id: str) -> Response:
        store.delete_operator_order(order_id)
        return Response(status_code=204)

    app.mount("/", mcp_app)
    return app


def app_from_environment() -> FastAPI:
    configure_logging()
    endpoint = os.environ["TABLES_ENDPOINT"]
    table_name = os.environ["TABLES_NAME"]
    storage_mode = os.environ.get("TABLES_AUTH_MODE", "managed_identity")
    if storage_mode == "azurite":
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.path != "/devstoreaccount1"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Azurite requires a loopback development-storage endpoint")
        credential = TableClient.from_connection_string(
            "UseDevelopmentStorage=true", table_name=table_name
        ).credential
        insights = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
    elif storage_mode == "managed_identity":
        credential = ManagedIdentityCredential(client_id=os.environ.get("AZURE_CLIENT_ID"))
        insights = os.environ["APPLICATIONINSIGHTS_CONNECTION_STRING"]
    else:
        raise ValueError("TABLES_AUTH_MODE must be managed_identity or azurite")
    auth_mode = os.environ.get("AUTH_MODE", "entra")
    if auth_mode == "entra":
        authorizer = EntraAuthorizer(
            os.environ["ENTRA_TENANT_ID"],
            os.environ["ENTRA_API_CLIENT_ID"],
            os.environ.get("GATEWAY_MCP_PRINCIPAL_ID"),
            os.environ.get("GATEWAY_MCP_CLIENT_ID"),
        )
        operator_config = {
            "authMode": "entra",
            "tenantId": str(UUID(os.environ["ENTRA_TENANT_ID"])),
            "clientId": str(UUID(os.environ["OPERATOR_SPA_CLIENT_ID"])),
            "scope": f"api://{UUID(os.environ['ENTRA_API_CLIENT_ID'])}/Operator.Access",
        }
    elif (
        auth_mode == "disabled"
        and storage_mode == "azurite"
        and "CONTAINER_APP_NAME" not in os.environ
    ):
        authorizer = None
        operator_config = {"authMode": "disabled"}
    else:
        raise ValueError("AUTH_MODE must be entra, or disabled with local Azurite storage")
    table = TableServiceClient(endpoint=endpoint, credential=credential).create_table_if_not_exists(
        table_name
    )
    return create_app(
        TableStore(table),
        authorizer=authorizer,
        tracer=azure_tracer(insights) if insights is not None else None,
        operator_config=operator_config,
    )
