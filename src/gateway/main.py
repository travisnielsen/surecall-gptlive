from __future__ import annotations

import asyncio
import logging
import os
from contextlib import AsyncExitStack
from functools import partial
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

import uvicorn
from azure.ai.projects.aio import AIProjectClient
from azure.identity.aio import AzureCliCredential, ManagedIdentityCredential
from fastapi import FastAPI

from .acs import AcsCallControl
from .app import GatewaySettings, create_app
from .auth import ProviderTokenVerifier
from .call_context import CallContextBackend
from .call_observer import parse_reasoning_effort, project_call_observer
from .calls import Call, is_valid_caller_phone
from .live_directives import OrderContext
from .mcp_client import McpConnectivityClient
from .media import FoundryLiveConnector, GuardedSend, LiveMediaRelay, Playback
from .recording import start_call_recording
from .telemetry import create_gateway_telemetry
from .workflow_actions import create_workflow_runtime
from .workflow_runtime import WorkflowRuntime

_ACS_ISSUER = "https://acscallautomation.communication.azure.com"
_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def _configure_logging() -> None:
    level = os.environ.get("GATEWAY_LOG_LEVEL", "INFO").strip().upper()
    if level not in _LOG_LEVELS:
        raise ValueError("GATEWAY_LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR, or CRITICAL")
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("gateway").setLevel(level)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("azure").setLevel(logging.WARNING)
    logging.getLogger("websockets.client").setLevel(logging.WARNING)


def _https_origin(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/")
    ):
        raise ValueError("ACS endpoint must be an HTTPS origin")
    return value.rstrip("/")


def app_from_environment() -> FastAPI:
    _configure_logging()
    log_caller_id = os.environ.get("GATEWAY_LOG_CALLER_ID", "false").strip().lower()
    if log_caller_id not in {"true", "false"}:
        raise ValueError("GATEWAY_LOG_CALLER_ID must be true or false")
    export_logs = os.environ.get("GATEWAY_EXPORT_LOGS", "false").strip().lower()
    if export_logs not in {"true", "false"}:
        raise ValueError("GATEWAY_EXPORT_LOGS must be true or false")
    record_calls = os.environ.get("GATEWAY_RECORD_CALLS", "false").strip().lower()
    if record_calls not in {"true", "false"}:
        raise ValueError("GATEWAY_RECORD_CALLS must be true or false")
    settings = GatewaySettings(
        public_url=os.environ["GATEWAY_PUBLIC_URL"],
        acs_resource_id=os.environ["ACS_RESOURCE_ID"],
        target_raw_id=os.environ["ACS_TARGET_RAW_ID"],
        max_calls=int(os.environ.get("GATEWAY_MAX_CALLS", "1")),
        log_caller_id=log_caller_id == "true",
    )
    observer_name = os.environ["FOUNDRY_CALL_OBSERVER_AGENT_NAME"]
    observer_version = os.environ["FOUNDRY_CALL_OBSERVER_AGENT_VERSION"]
    voice_name = os.environ["FOUNDRY_VOICE_AGENT_NAME"]
    voice_version = os.environ["FOUNDRY_VOICE_AGENT_VERSION"]
    for name, version in ((observer_name, observer_version), (voice_name, voice_version)):
        if (
            not name.strip()
            or name != name.strip()
            or not version.isdecimal()
            or int(version) < 1
        ):
            raise ValueError("Invalid Foundry agent name or version")
    reasoning_effort = parse_reasoning_effort(
        os.environ.get("FOUNDRY_CALL_OBSERVER_REASONING_EFFORT", "low")
    )
    transfer_number = os.environ["GATEWAY_TRANSFER_NUMBER"]
    if not is_valid_caller_phone(transfer_number):
        raise ValueError("GATEWAY_TRANSFER_NUMBER must be a valid phone number")
    mcp_auth_mode = os.environ.get("MCP_AUTH_MODE", "entra")
    if mcp_auth_mode == "disabled" and "CONTAINER_APP_NAME" in os.environ:
        raise ValueError("Unauthenticated MCP is not allowed in a hosted gateway")
    greeting_protection = float(os.environ.get("GATEWAY_GREETING_PROTECTION_SECONDS", "5"))
    if not 0 <= greeting_protection <= 30:
        raise ValueError("GATEWAY_GREETING_PROTECTION_SECONDS must be between 0 and 30")
    order_context = OrderContext(
        ZoneInfo(os.environ.get("GATEWAY_TIMEZONE", OrderContext().timezone.key)),
        int(os.environ.get("GATEWAY_ORDER_CONTEXT_MAX_BYTES", OrderContext().max_bytes)),
    )
    if order_context.max_bytes < 0:
        raise ValueError("GATEWAY_ORDER_CONTEXT_MAX_BYTES must not be negative")
    tenant_id = str(UUID(os.environ["EVENTGRID_TENANT_ID"]))
    audience = str(UUID(os.environ["EVENTGRID_AUDIENCE"]))
    eventgrid_client = str(UUID(os.environ["EVENTGRID_CLIENT_ID"]))
    azure_auth_mode = os.environ.get("GATEWAY_AZURE_AUTH_MODE", "managed_identity")
    if azure_auth_mode == "managed_identity":
        credential = ManagedIdentityCredential(client_id=str(UUID(os.environ["AZURE_CLIENT_ID"])))
    elif azure_auth_mode == "azure_cli":
        credential = AzureCliCredential()
    else:
        raise ValueError("GATEWAY_AZURE_AUTH_MODE must be managed_identity or azure_cli")
    eventgrid_auth = ProviderTokenVerifier(
        issuer=f"https://login.microsoftonline.com/{tenant_id}/v2.0",
        audience=audience,
        jwks_url=f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys",
        client_id=eventgrid_client,
        required_role="AzureEventGridSecureWebhookSubscriber",
    )
    acs_auth = ProviderTokenVerifier(
        issuer=_ACS_ISSUER,
        audience=str(UUID(os.environ["ACS_AUTH_AUDIENCE"])),
        jwks_url=f"{_ACS_ISSUER}/calling/keys",
    )
    acs = AcsCallControl(_https_origin(os.environ["ACS_ENDPOINT"]), credential)
    mcp_scope = (
        f"api://{UUID(os.environ['ENTRA_API_CLIENT_ID'])}/.default"
        if mcp_auth_mode == "entra"
        else None
    )
    mcp = McpConnectivityClient(
        os.environ["MCP_ENDPOINT"], mcp_scope, credential, auth_mode=mcp_auth_mode
    )
    project_endpoint = os.environ["FOUNDRY_PROJECT_ENDPOINT"]
    connector = FoundryLiveConnector(project_endpoint, voice_name, voice_version, credential)
    telemetry = create_gateway_telemetry(
        os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING"),
        export_logs=export_logs == "true",
    )
    observer_resources = AsyncExitStack()
    warm_up_tasks: set[asyncio.Task[None]] = set()
    workflow_backend = CallContextBackend(mcp, telemetry=telemetry)

    async def startup() -> None:
        project = await observer_resources.enter_async_context(
            AIProjectClient(endpoint=project_endpoint, credential=credential)
        )
        app.state.call_observer = await observer_resources.enter_async_context(
            project_call_observer(
                project,
                agent_name=observer_name,
                agent_version=observer_version,
                telemetry=telemetry,
                reasoning_effort=reasoning_effort,
            )
        )
        # Runs in the background so startup readiness is not delayed.
        warm_up_tasks.add(asyncio.create_task(app.state.call_observer.warm_up()))

    async def shutdown() -> None:
        try:
            for task in warm_up_tasks:
                task.cancel()
            await asyncio.gather(*warm_up_tasks, return_exceptions=True)
            warm_up_tasks.clear()
            app.state.call_observer = None
            await observer_resources.aclose()
        finally:
            try:
                await acs.close()
            finally:
                try:
                    await credential.close()
                finally:
                    await asyncio.to_thread(telemetry.shutdown)

    def workflow_factory(call: Call, send: GuardedSend, playback: Playback) -> WorkflowRuntime:
        interpreter = app.state.call_observer
        if interpreter is None:
            raise RuntimeError("workflow dependencies are unavailable")
        return create_workflow_runtime(
            call, interpreter, workflow_backend, acs, transfer_number, send, playback,
            order_context,
        )

    app = create_app(
        settings,
        eventgrid_auth,
        acs_auth,
        acs,
        LiveMediaRelay(
            connector,
            workflow_observer_factory=workflow_factory,
            greeting_protection_seconds=greeting_protection,
            telemetry=telemetry,
            start_recording=(
                partial(
                    start_call_recording, acs, callback_base=settings.public_url.rstrip("/")
                )
                if record_calls == "true"
                else None
            ),
        ),
        caller_lookup=mcp,
        startup=startup,
        shutdown=shutdown,
        telemetry=telemetry,
    )
    app.state.call_observer = None
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(
        "gateway.main:app_from_environment",
        factory=True,
        host="0.0.0.0",
        port=int(os.environ.get("GATEWAY_PORT", "8000")),
        access_log=False,
        proxy_headers=False,
    )
