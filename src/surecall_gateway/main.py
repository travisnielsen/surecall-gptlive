from __future__ import annotations

import asyncio
import logging
import os
from contextlib import AsyncExitStack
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
from .calls import Call, is_valid_caller_phone
from .delegation import ConnectivityDelegation
from .live_directives import OrderContext
from .mcp_client import McpConnectivityClient
from .media import FoundryLiveConnector, GuardedSend, LiveMediaRelay, Playback
from .order_matcher import project_order_matcher
from .semantic import parse_reasoning_effort, project_interpreter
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
    logging.getLogger("surecall.gateway").setLevel(level)
    logging.getLogger("surecall_gateway").setLevel(level)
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
    settings = GatewaySettings(
        public_url=os.environ["GATEWAY_PUBLIC_URL"],
        acs_resource_id=os.environ["ACS_RESOURCE_ID"],
        target_raw_id=os.environ["ACS_TARGET_RAW_ID"],
        max_calls=int(os.environ.get("GATEWAY_MAX_CALLS", "1")),
        log_caller_id=log_caller_id == "true",
    )
    semantic_name = os.environ.get("FOUNDRY_POLICY_AGENT_NAME")
    semantic_version = os.environ.get("FOUNDRY_POLICY_AGENT_VERSION")
    reasoning_effort = parse_reasoning_effort(
        os.environ.get("FOUNDRY_POLICY_REASONING_EFFORT", "low")
    )
    if (semantic_name is None) != (semantic_version is None):
        raise ValueError("FOUNDRY_POLICY_AGENT_NAME and VERSION must be configured together")
    if semantic_name is not None and (
        not semantic_name.strip()
        or semantic_name != semantic_name.strip()
        or semantic_version is None
        or not semantic_version.isdecimal()
        or int(semantic_version) < 1
    ):
        raise ValueError("Invalid semantic agent name or version")
    matcher_name = os.environ.get("FOUNDRY_ORDER_MATCHER_NAME")
    matcher_version = os.environ.get("FOUNDRY_ORDER_MATCHER_VERSION")
    if (matcher_name is None) != (matcher_version is None):
        raise ValueError("FOUNDRY_ORDER_MATCHER_NAME and VERSION must be configured together")
    if matcher_name is not None and (
        semantic_name is None
        or not matcher_name.strip()
        or matcher_name != matcher_name.strip()
        or matcher_version is None
        or not matcher_version.isdecimal()
        or int(matcher_version) < 1
    ):
        raise ValueError("Invalid order matcher name or version")
    workflow_value = os.environ.get("GATEWAY_ENABLE_WORKFLOW", "false").strip().lower()
    if workflow_value not in {"true", "false"}:
        raise ValueError("GATEWAY_ENABLE_WORKFLOW must be true or false")
    workflow_enabled = workflow_value == "true"
    transfer_number = os.environ.get("GATEWAY_TRANSFER_NUMBER")
    workflow_voice_name = os.environ.get("GATEWAY_WORKFLOW_VOICE_AGENT_NAME")
    workflow_voice_version = os.environ.get("GATEWAY_WORKFLOW_VOICE_AGENT_VERSION")
    mcp_auth_mode = os.environ.get("MCP_AUTH_MODE", "entra")
    if workflow_enabled and (
        semantic_name is None
        or matcher_name is None
        or not is_valid_caller_phone(transfer_number)
        or (mcp_auth_mode == "disabled" and "CONTAINER_APP_NAME" in os.environ)
        or not workflow_voice_name
        or workflow_voice_name != workflow_voice_name.strip()
        or workflow_voice_name == os.environ["FOUNDRY_VOICE_AGENT_NAME"]
        or workflow_voice_version is None
        or not workflow_voice_version.isdecimal()
        or int(workflow_voice_version) < 1
    ):
        raise ValueError(
            "Workflow requires versioned semantic, matcher and separate voice agents, "
            "supported backend access, and a valid transfer destination"
        )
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
    connector = FoundryLiveConnector(
        project_endpoint,
        workflow_voice_name if workflow_enabled and workflow_voice_name else
        os.environ["FOUNDRY_VOICE_AGENT_NAME"],
        workflow_voice_version if workflow_enabled and workflow_voice_version else
        os.environ["FOUNDRY_VOICE_AGENT_VERSION"],
        credential,
    )
    telemetry = create_gateway_telemetry(
        os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING"),
        export_logs=export_logs == "true",
    )
    semantic_resources = AsyncExitStack()
    warm_up_tasks: set[asyncio.Task[None]] = set()
    workflow_backend = CallContextBackend(mcp, telemetry=telemetry) if workflow_enabled else None

    async def startup() -> None:
        app.state.semantic_interpreter = None
        app.state.order_matcher = None
        if semantic_name is not None and semantic_version is not None:
            project = await semantic_resources.enter_async_context(
                AIProjectClient(endpoint=project_endpoint, credential=credential)
            )
            app.state.semantic_interpreter = await semantic_resources.enter_async_context(
                project_interpreter(
                    project,
                    agent_name=semantic_name,
                    agent_version=semantic_version,
                    telemetry=telemetry,
                    reasoning_effort=reasoning_effort,
                )
            )
            if matcher_name is not None and matcher_version is not None:
                app.state.order_matcher = await semantic_resources.enter_async_context(
                    project_order_matcher(
                        project,
                        agent_name=matcher_name,
                        agent_version=matcher_version,
                        telemetry=telemetry,
                    )
                )
            # Runs in the background so startup readiness is not delayed.
            warm_up_tasks.add(asyncio.create_task(app.state.semantic_interpreter.warm_up()))

    async def shutdown() -> None:
        try:
            for task in warm_up_tasks:
                task.cancel()
            await asyncio.gather(*warm_up_tasks, return_exceptions=True)
            warm_up_tasks.clear()
            app.state.semantic_interpreter = None
            app.state.order_matcher = None
            await semantic_resources.aclose()
        finally:
            try:
                await acs.close()
            finally:
                try:
                    await credential.close()
                finally:
                    await asyncio.to_thread(telemetry.shutdown)

    def workflow_factory(call: Call, send: GuardedSend, playback: Playback) -> WorkflowRuntime:
        interpreter = app.state.semantic_interpreter
        matcher = app.state.order_matcher
        if (
            workflow_backend is None
            or interpreter is None
            or matcher is None
            or transfer_number is None
        ):
            raise RuntimeError("workflow dependencies are unavailable")
        return create_workflow_runtime(
            call, interpreter, matcher, workflow_backend, acs, transfer_number, send, playback,
            order_context,
        )

    app = create_app(
        settings,
        eventgrid_auth,
        acs_auth,
        acs,
        LiveMediaRelay(
            connector,
            lambda: ConnectivityDelegation(mcp),
            workflow_observer_factory=workflow_factory if workflow_enabled else None,
            greeting_protection_seconds=greeting_protection,
            telemetry=telemetry,
        ),
        caller_lookup=mcp,
        startup=startup,
        shutdown=shutdown,
        telemetry=telemetry,
    )
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(
        "surecall_gateway.main:app_from_environment",
        factory=True,
        host="0.0.0.0",
        port=int(os.environ.get("GATEWAY_PORT", "8000")),
        access_log=False,
        proxy_headers=False,
    )
