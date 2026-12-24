from __future__ import annotations

import logging
import os
from urllib.parse import urlsplit
from uuid import UUID

import uvicorn
from azure.identity.aio import AzureCliCredential, ManagedIdentityCredential
from fastapi import FastAPI

from .acs import AcsCallControl
from .app import GatewaySettings, create_app
from .auth import ProviderTokenVerifier
from .delegation import ConnectivityDelegation
from .mcp_client import McpConnectivityClient
from .media import FoundryLiveConnector, LiveMediaRelay

_ACS_ISSUER = "https://acscallautomation.communication.azure.com"
_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def _configure_logging() -> None:
    level = os.environ.get("GATEWAY_LOG_LEVEL", "INFO").strip().upper()
    if level not in _LOG_LEVELS:
        raise ValueError("GATEWAY_LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR, or CRITICAL")
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("surecall.gateway").setLevel(level)
    logging.getLogger("httpx").setLevel(logging.WARNING)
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
    settings = GatewaySettings(
        public_url=os.environ["GATEWAY_PUBLIC_URL"],
        acs_resource_id=os.environ["ACS_RESOURCE_ID"],
        target_raw_id=os.environ["ACS_TARGET_RAW_ID"],
        max_calls=int(os.environ.get("GATEWAY_MAX_CALLS", "1")),
        log_caller_id=log_caller_id == "true",
    )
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
    mcp_auth_mode = os.environ.get("MCP_AUTH_MODE", "entra")
    mcp_scope = (
        f"api://{UUID(os.environ['ENTRA_API_CLIENT_ID'])}/.default"
        if mcp_auth_mode == "entra"
        else None
    )
    mcp = McpConnectivityClient(
        os.environ["MCP_ENDPOINT"], mcp_scope, credential, auth_mode=mcp_auth_mode
    )
    connector = FoundryLiveConnector(
        os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        os.environ["FOUNDRY_VOICE_AGENT_NAME"],
        os.environ["FOUNDRY_VOICE_AGENT_VERSION"],
        credential,
    )

    async def shutdown() -> None:
        try:
            await acs.close()
        finally:
            await credential.close()

    return create_app(
        settings,
        eventgrid_auth,
        acs_auth,
        acs,
        LiveMediaRelay(connector, lambda: ConnectivityDelegation(mcp)),
        caller_lookup=mcp,
        shutdown=shutdown,
    )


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
