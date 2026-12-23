from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import re
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from azure.data.tables import TableClient, TableServiceClient
from azure.identity import ManagedIdentityCredential
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from opentelemetry.trace import Tracer, get_current_span
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from ..auth import Authorizer, EntraAuthorizer
from ..backend.table_store import Conflict, DemoError, NotFound, TableStore, Unavailable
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


class OrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issue_revision: int = Field(ge=1)
    safety_revision: int = Field(ge=1)


class OperatorOrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    woId: str = Field(max_length=100)
    description: str = Field(max_length=512)
    status: str = Field(max_length=80)


class OperatorOrderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(max_length=512)
    status: str = Field(max_length=80)


def create_app(
    store: TableStore,
    *,
    authorizer: Authorizer | None,
    tracer: Tracer | None = None,
    diagnostic_key: str | None = None,
    diagnostic_run: str | None = None,
    operator_config: dict[str, str] | None = None,
) -> FastAPI:
    if bool(diagnostic_key) != bool(diagnostic_run):
        raise ValueError("diagnostic run and key must be configured together")
    if diagnostic_key and (
        len(diagnostic_key) < 32
        or not diagnostic_key.isascii()
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", diagnostic_run or "")
    ):
        raise ValueError("invalid diagnostic run or key")
    logging.getLogger("azure").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    server = create_server(store, tracer)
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
            else:
                status = await run_in_threadpool(
                    authorizer.authorize,
                    request.headers.get("authorization", ""),
                    mcp=request.url.path.rstrip("/") == "/mcp",
                )
                if status != 200:
                    return JSONResponse(
                        {"detail": "Authentication or authorization failed"}, status_code=status
                    )
            if (
                request.url.path.rstrip("/") == "/mcp"
                and tracer and diagnostic_key and diagnostic_run
            ):
                with tracer.start_as_current_span(
                    "mcp_request", record_exception=False, set_status_on_exception=False
                ) as span:
                    span.set_attribute("surecall.diagnostic_run", diagnostic_run)
                    for header in (
                        "baggage",
                        "tracestate",
                        "mcp-session-id",
                        "x-ms-foundry-baggage",
                        "x-ms-conversation-id",
                        "x-ms-call-id",
                    ):
                        span.set_attribute(f"surecall.{header}.present", header in request.headers)
                    for header in ("traceparent", "x-ms-client-request-id"):
                        value = request.headers.get(header)
                        span.set_attribute(f"surecall.{header}.present", value is not None)
                        if value is not None and len(value) <= 256:
                            fingerprint = hmac.new(
                                diagnostic_key.encode(), value.encode(), sha256
                            ).hexdigest()
                            span.set_attribute(f"surecall.{header}.fingerprint", fingerprint)
                    context = TraceContextTextMapPropagator().extract(dict(request.headers))
                    incoming = get_current_span(context).get_span_context()
                    span.set_attribute("surecall.traceparent.valid", incoming.is_valid)
                    if incoming.is_valid:
                        trace_id = f"{incoming.trace_id:032x}"
                        fingerprint = hmac.new(
                            diagnostic_key.encode(), trace_id.encode(), sha256
                        ).hexdigest()
                        span.set_attribute("surecall.incoming_trace_id.fingerprint", fingerprint)
                    response = await call_next(request)
                    span.set_attribute("http.response.status_code", response.status_code)
                    return response
            return await call_next(request)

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

    @app.post("/api/callers", status_code=201)
    def create_caller(payload: CallerInput) -> dict[str, object]:
        address = payload.model_dump(
            exclude={"callerPhone", "unit", "caller"}, exclude_none=True
        )
        return store.create_caller(payload.callerPhone, payload.unit, payload.caller, **address)

    @app.get("/api/callers")
    def list_callers() -> list[dict[str, object]]:
        return store.list_callers()

    @app.get("/api/callers/{phone}")
    def get_caller(phone: str) -> list[dict[str, object]]:
        return store.caller_history(phone)

    @app.put("/api/callers/{phone}")
    def update_caller(phone: str, payload: CallerInput) -> dict[str, str]:
        address = payload.model_dump(
            exclude={"callerPhone", "unit", "caller"}, exclude_none=True
        )
        return store.update_caller(
            phone, payload.callerPhone, payload.unit, payload.caller, **address
        )

    @app.delete("/api/callers/{phone}", status_code=204)
    def delete_caller(phone: str) -> Response:
        store.delete_caller(phone)
        return Response(status_code=204)

    @app.post("/api/callers/{phone}/work-orders", status_code=201)
    def create_operator_order(phone: str, payload: OperatorOrderInput) -> dict[str, object]:
        return store.create_operator_order(phone, payload.woId, payload.description, payload.status)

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
    def update_operator_order(
        order_id: str, payload: OperatorOrderUpdate
    ) -> dict[str, object]:
        return store.update_operator_order(order_id, payload.description, payload.status)

    @app.delete("/api/work-orders/{order_id}", status_code=204)
    def delete_operator_order(order_id: str) -> Response:
        store.delete_operator_order(order_id)
        return Response(status_code=204)

    app.mount("/", mcp_app)
    return app


def app_from_environment() -> FastAPI:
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
        diagnostic_key = os.environ.get("DIAGNOSTIC_HMAC_KEY")
        diagnostic_run = os.environ.get("DIAGNOSTIC_RUN_LABEL")
    elif storage_mode == "managed_identity":
        credential = ManagedIdentityCredential(client_id=os.environ.get("AZURE_CLIENT_ID"))
        insights = os.environ["APPLICATIONINSIGHTS_CONNECTION_STRING"]
        diagnostic_key = os.environ["DIAGNOSTIC_HMAC_KEY"]
        diagnostic_run = os.environ["DIAGNOSTIC_RUN_LABEL"]
    else:
        raise ValueError("TABLES_AUTH_MODE must be managed_identity or azurite")
    auth_mode = os.environ.get("AUTH_MODE", "entra")
    if auth_mode == "entra":
        authorizer = EntraAuthorizer(
            os.environ["ENTRA_TENANT_ID"],
            os.environ["ENTRA_API_CLIENT_ID"],
            os.environ["FOUNDRY_MCP_PRINCIPAL_ID"],
            os.environ["FOUNDRY_MCP_CLIENT_ID"],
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
        TableStore(table, azurite=storage_mode == "azurite"),
        authorizer=authorizer,
        tracer=azure_tracer(insights) if insights is not None else None,
        diagnostic_key=diagnostic_key,
        diagnostic_run=diagnostic_run,
        operator_config=operator_config,
    )
