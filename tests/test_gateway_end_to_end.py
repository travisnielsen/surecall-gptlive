import asyncio
import json
import queue
import re
import time
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from surecall_backend.api.app import create_app as create_backend
from surecall_backend.auth import EntraAuthorizer
from surecall_backend.backend.table_store import TableStore
from surecall_gateway.app import GatewaySettings, create_app
from surecall_gateway.delegation import ConnectivityDelegation
from surecall_gateway.mcp_client import McpConnectivityClient
from surecall_gateway.media import LiveMediaRelay
from tests.test_gateway_app import FakeAuthorizer, FakeCallControl
from tests.test_gateway_delegation import Credential
from tests.test_hosted_backend import FakeTable

TENANT = "11111111-1111-1111-1111-111111111111"
AUDIENCE = "22222222-2222-2222-2222-222222222222"
PROJECT_PRINCIPAL = "33333333-3333-3333-3333-333333333333"
PROJECT_CLIENT = "44444444-4444-4444-4444-444444444444"
GATEWAY_PRINCIPAL = "55555555-5555-5555-5555-555555555555"
GATEWAY_CLIENT = "66666666-6666-6666-6666-666666666666"


class ScriptedLive:
    def __init__(self):
        self.events = asyncio.Queue()
        self.comments = queue.Queue()
        self.thinking = queue.Queue()
        self.events.put_nowait(
            {"type": "session.started", "session": {"delegation": {"type": "client"}}}
        )
        self.events.put_nowait(
            {
                "type": "session.input_transcript.delta",
                "delta": "check backend connection",
                "start_ms": 100,
                "end_ms": 900,
                "boundary_trusted": True,
            }
        )
        self.events.put_nowait(
            {
                "type": "session.delegation.created",
                "offset_ms": 1000,
                "delegation": {"id": "request-1", "target": "client"},
            }
        )

    async def recv(self):
        return json.dumps(await self.events.get())

    async def send(self, raw):
        event = json.loads(raw)
        if event["type"] == "session.thinking.append":
            self.thinking.put(event)
            self.events.put_nowait(
                {"type": "session.thinking.appended", "client_event_id": event["event_id"]}
            )
        elif event["type"] == "session.commentary.append":
            self.comments.put(event)
            self.events.put_nowait({"type": "session.closed"})


class ScriptedConnector:
    def __init__(self, live):
        self.live = live
        self.greetings = []

    @asynccontextmanager
    async def open(self, greeting_suffix=None):
        self.greetings.append(greeting_suffix)
        yield self.live


class GatewayEndToEndTests(unittest.TestCase):
    def test_simulated_call_reaches_real_mcp_and_reports_actual_outcome(self):
        for token, expected in (
            ("mcp-token", "The SureCall backend connection is working."),
            ("operator-token", "The backend connection check was not authorized."),
            ("unavailable", "I could not verify the backend connection."),
        ):
            with self.subTest(token=token):
                self._run_call(token, expected)

    def test_matched_call_uses_lookup_for_first_greeting_and_client_delegation(self):
        self._run_call("mcp-token", "The SureCall backend connection is working.", matched=True)

    def _run_call(self, token, expected, *, matched=False):
        now = datetime.now(UTC)
        authorizer = EntraAuthorizer(TENANT, AUDIENCE, GATEWAY_PRINCIPAL, GATEWAY_CLIENT)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        patcher = patch.object(
            authorizer.keys,
            "get_signing_key_from_jwt",
            return_value=SimpleNamespace(key=key.public_key()),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        issued = int(time.time())
        access_token = jwt.encode(
            {
                "iss": authorizer.issuer,
                "aud": AUDIENCE,
                "tid": TENANT,
                "ver": "2.0",
                "iat": issued,
                "nbf": issued - 1,
                "exp": issued + 300,
                "oid": GATEWAY_PRINCIPAL,
                "azp": GATEWAY_CLIENT if token != "operator-token" else PROJECT_CLIENT,
                "roles": ["Surecall.Mcp"],
            },
            key,
            algorithm="RS256",
        )
        store = TableStore(FakeTable())
        if matched:
            store.create_caller("12045550100", "TEST-1", "Demo Caller")
        backend = create_backend(store, authorizer=authorizer)

        def disconnected(request):
            raise httpx.ConnectError("unavailable", request=request)

        transport = (
            httpx.MockTransport(disconnected)
            if token == "unavailable"
            else httpx.ASGITransport(app=backend)
        )
        mcp = McpConnectivityClient(
            "https://backend.example/mcp",
            f"api://{AUDIENCE}/.default",
            Credential(access_token),
            transport=transport,
        )
        live = ScriptedLive()
        connector = ScriptedConnector(live)
        acs = FakeCallControl()
        gateway = create_app(
            GatewaySettings(
                "https://gateway.example", "/subscriptions/test/acs", "28:orgid:target"
            ),
            FakeAuthorizer("Bearer event-grid"),
            FakeAuthorizer("Bearer acs"),
            acs,
            LiveMediaRelay(
                connector,
                lambda: ConnectivityDelegation(mcp, settle_seconds=0.01, transcript_timeout=0.2),
            ),
            now=lambda: now,
            caller_lookup=mcp,
        )
        gateway_lifespan = gateway.router.lifespan_context

        @asynccontextmanager
        async def lifespan(app):
            async with backend.router.lifespan_context(backend), gateway_lifespan(app):
                yield

        gateway.router.lifespan_context = lifespan
        event = {
            "id": "event-1",
            "topic": "/subscriptions/test/acs",
            "eventType": "Microsoft.Communication.IncomingCall",
            "eventTime": now.isoformat(),
            "data": {"incomingCallContext": "opaque", "to": {"rawId": "28:orgid:target"}},
        }
        if matched:
            event["data"]["from"] = {
                "kind": "phoneNumber",
                "rawId": "4:+12045550100",
                "phoneNumber": {"value": "+12045550100"},
            }
        with self.assertLogs("surecall", level="INFO") as logs, TestClient(gateway) as client:
            response = client.post(
                "/events", json=[event], headers={"authorization": "Bearer event-grid"}
            )
            self.assertEqual(response.status_code, 200)
            media_path = urlsplit(acs.answers[0][2]).path
            with client.websocket_connect(
                media_path,
                headers={"authorization": "Bearer acs", "x-ms-call-connection-id": "connection-1"},
            ) as websocket:
                websocket.send_text(
                    json.dumps(
                        {
                            "kind": "AudioMetadata",
                            "audioMetadata": {
                                "encoding": "PCM",
                                "sampleRate": 24000,
                                "channels": 1,
                                "length": 960,
                            },
                        }
                    )
                )
                result = live.comments.get(timeout=5)
                self.assertEqual(result["delegation_id"], "request-1")
                self.assertEqual(result["content"], expected)
        if matched:
            self.assertEqual(connector.greetings, ["How can I help you Demo Caller?"])
            self.assertIn("Demo Caller", live.thinking.get(timeout=1)["content"])
            self.assertNotIn("Demo Caller", "\n".join(logs.output))
            self.assertNotIn("+12045550100", "\n".join(logs.output))
        if token == "mcp-token":
            gateway_completion = next(
                message for message in logs.output if "MCP connectivity check completed" in message
            )
            backend_execution = next(
                message for message in logs.output if "MCP connectivity check executed" in message
            )
            gateway_id = re.search(r"correlation_id=([0-9a-f-]{36})", gateway_completion)
            backend_id = re.search(r"correlation_id=([0-9a-f-]{36})", backend_execution)
            self.assertIsNotNone(gateway_id)
            self.assertIsNotNone(backend_id)
            assert gateway_id is not None and backend_id is not None
            self.assertEqual(gateway_id.group(1), backend_id.group(1))
            self.assertIn("outcome=confirmed", gateway_completion)


if __name__ == "__main__":
    unittest.main()
