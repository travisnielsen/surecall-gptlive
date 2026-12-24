from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from azure.core.credentials_async import AsyncTokenCredential
from azure.core.exceptions import AzureError
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError

logger = logging.getLogger("surecall.gateway")
_E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")


class ConnectivityOutcome(Enum):
    CONFIRMED = "confirmed"
    DENIED = "denied"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


class CallerLookupOutcome(Enum):
    MATCHED = "matched"
    NOT_FOUND = "not_found"
    AMBIGUOUS = "ambiguous"
    INVALID = "invalid"
    DENIED = "denied"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class CallerLookupResult:
    outcome: CallerLookupOutcome
    greeting_name: str | None = None


def _authorization_denied(error: BaseException) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in {401, 403}
    if isinstance(error, BaseExceptionGroup):
        return any(_authorization_denied(child) for child in error.exceptions)
    return False


class McpConnectivityClient:
    def __init__(
        self,
        endpoint: str,
        scope: str | None,
        credential: AsyncTokenCredential | None,
        *,
        auth_mode: str = "entra",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        url = urlsplit(endpoint)
        if (
            not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path.rstrip("/") != "/mcp"
        ):
            raise ValueError("Invalid MCP endpoint")
        if auth_mode == "entra":
            if url.scheme != "https":
                raise ValueError("Authenticated MCP endpoint must use HTTPS")
            if not scope or not scope.startswith("api://") or not scope.endswith("/.default"):
                raise ValueError("MCP scope must use the backend application ID URI")
            if credential is None:
                raise ValueError("Authenticated MCP requires a credential")
        elif auth_mode == "disabled":
            if url.scheme != "http" or url.hostname != "127.0.0.1" or url.port is None:
                raise ValueError("Unauthenticated MCP requires a loopback HTTP endpoint and port")
        else:
            raise ValueError("MCP_AUTH_MODE must be entra or disabled")
        self.endpoint = endpoint.rstrip("/")
        self.scope = scope
        self.credential = credential
        self.auth_mode = auth_mode
        self.transport = transport

    async def check(self) -> ConnectivityOutcome:
        correlation_id = str(uuid4())
        logger.info("MCP connectivity check started: correlation_id=%s", correlation_id)
        try:
            async with asyncio.timeout(12):
                headers = {"X-Surecall-Check-Id": correlation_id}
                if self.auth_mode == "entra":
                    assert self.credential is not None and self.scope is not None
                    token = await self.credential.get_token(self.scope)
                    headers["Authorization"] = f"Bearer {token.token}"
                async with httpx.AsyncClient(
                    headers=headers,
                    transport=self.transport,
                    timeout=httpx.Timeout(8),
                    follow_redirects=False,
                    trust_env=self.auth_mode != "disabled",
                ) as client:
                    async with streamable_http_client(self.endpoint, http_client=client) as streams:
                        async with ClientSession(streams[0], streams[1]) as session:
                            await session.initialize()
                            result = await session.call_tool("check_connectivity", {})
        except (AzureError, httpx.HTTPError, McpError, TimeoutError, ExceptionGroup) as error:
            if _authorization_denied(error):
                logger.warning("MCP connectivity check denied")
                outcome = ConnectivityOutcome.DENIED
            else:
                logger.warning("MCP connectivity check unavailable")
                outcome = ConnectivityOutcome.UNAVAILABLE
        else:
            outcome = self._outcome(result.isError, result.structuredContent)
        logger.info(
            "MCP connectivity check completed: correlation_id=%s outcome=%s",
            correlation_id,
            outcome.value,
        )
        return outcome

    async def lookup_caller_greeting(self, caller_phone: str) -> CallerLookupResult:
        if not isinstance(caller_phone, str) or not _E164.fullmatch(caller_phone):
            return CallerLookupResult(CallerLookupOutcome.INVALID)
        try:
            async with asyncio.timeout(10):
                headers: dict[str, str] = {}
                if self.auth_mode == "entra":
                    assert self.credential is not None and self.scope is not None
                    token = await self.credential.get_token(self.scope)
                    headers["Authorization"] = f"Bearer {token.token}"
                async with httpx.AsyncClient(
                    headers=headers,
                    transport=self.transport,
                    timeout=httpx.Timeout(8),
                    follow_redirects=False,
                    trust_env=self.auth_mode != "disabled",
                ) as client:
                    async with streamable_http_client(self.endpoint, http_client=client) as streams:
                        async with ClientSession(streams[0], streams[1]) as session:
                            await session.initialize()
                            result = await session.call_tool(
                                "lookup_caller_greeting", {"caller_phone": caller_phone}
                            )
        except (AzureError, httpx.HTTPError, McpError, TimeoutError, ExceptionGroup) as error:
            if _authorization_denied(error):
                return CallerLookupResult(CallerLookupOutcome.DENIED)
            logger.warning("MCP caller lookup unavailable")
            return CallerLookupResult(CallerLookupOutcome.UNAVAILABLE)
        if result.isError:
            return CallerLookupResult(CallerLookupOutcome.UNAVAILABLE)
        content = result.structuredContent
        if not isinstance(content, dict) or not isinstance(content.get("outcome"), str):
            return CallerLookupResult(CallerLookupOutcome.INVALID)
        outcome = content["outcome"]
        if outcome == "matched":
            name = content.get("greeting_name")
            if (
                set(content) != {"outcome", "greeting_name"}
                or not isinstance(name, str)
                or not name
                or len(name) > 80
                or name != name.strip()
                or any(ord(character) < 32 or ord(character) == 127 for character in name)
            ):
                return CallerLookupResult(CallerLookupOutcome.INVALID)
            return CallerLookupResult(CallerLookupOutcome.MATCHED, name)
        outcomes = {
            "not_found": CallerLookupOutcome.NOT_FOUND,
            "ambiguous": CallerLookupOutcome.AMBIGUOUS,
            "invalid": CallerLookupOutcome.INVALID,
            "unavailable": CallerLookupOutcome.UNAVAILABLE,
            "blocked": CallerLookupOutcome.DENIED,
        }
        if set(content) != {"outcome"} or outcome not in outcomes:
            return CallerLookupResult(CallerLookupOutcome.INVALID)
        return CallerLookupResult(outcomes[outcome])

    @staticmethod
    def _outcome(is_error: bool, content: object) -> ConnectivityOutcome:
        if is_error:
            logger.warning("MCP connectivity tool failed")
            return ConnectivityOutcome.FAILED
        if (
            not isinstance(content, dict)
            or content.get("outcome") != "confirmed"
            or content.get("message") != "SureCall backend connection is working."
        ):
            logger.warning("MCP connectivity result was not confirmed")
            return ConnectivityOutcome.FAILED
        return ConnectivityOutcome.CONFIRMED
