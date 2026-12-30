import unittest
from types import SimpleNamespace

import httpx
from azure.core.credentials import AccessToken
from mcp.server.fastmcp import FastMCP

from backend.api.app import create_app
from backend.core.table_store import TableStore
from gateway.delegation import WorkflowDelegation
from gateway.mcp_client import (
    CallerLookupOutcome,
    CallerLookupResult,
    McpConnectivityClient,
)
from gateway.observation_state import ObservationDisposition
from gateway.workflow import WorkflowPhase
from tests.test_hosted_backend import FakeAuthorizer, FakeTable


class Credential:
    def __init__(self, value):
        self.value = value

    async def get_token(self, *scopes):
        return AccessToken(self.value, 9999999999)

    async def close(self):
        pass


def delegation(identifier, offset=1000):
    return {
        "type": "session.delegation.created",
        "offset_ms": offset,
        "delegation": {"id": identifier, "target": "client"},
    }


class DelegationTests(unittest.IsolatedAsyncioTestCase):
    async def test_workflow_delegation_rechecks_state_and_deduplicates(self):
        def snapshot(phase):
            return SimpleNamespace(
                phase=phase, off_topic_streak=0, disposition=ObservationDisposition.CONTINUE
            )

        workflow = SimpleNamespace(snapshot=snapshot(WorkflowPhase.RESOLVE_INTENT))
        sent = []
        requests = []
        attempts = 0

        async def guarded_send(event, allowed):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                workflow.snapshot = snapshot(WorkflowPhase.STATUS)
            if not allowed():
                return False
            sent.append(event)
            return True

        handler = WorkflowDelegation(
            workflow, guarded_send, request=requests.append, input_pending=lambda: False
        )
        event = delegation("one")
        await handler.created(event, None)
        await handler.created(event, None)
        self.assertEqual(attempts, 2)
        self.assertEqual(requests, ["one"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["delegation_id"], "one")
        self.assertIn("status", sent[0]["content"])
        self.assertNotIn("resolve_intent", sent[0]["content"])
        with self.assertRaises(ValueError):
            await handler.created(delegation("bad", offset=-1), None)
        await handler.close()

    async def test_local_unauthenticated_mcp(self):
        store = TableStore(FakeTable())
        store.create_caller("12045550100", "TEST-1", "Demo Caller")
        backend = create_app(store, authorizer=None)
        async with backend.router.lifespan_context(backend):
            client = McpConnectivityClient(
                "http://127.0.0.1:8002/mcp",
                None,
                None,
                auth_mode="disabled",
                transport=httpx.ASGITransport(app=backend),
            )
            self.assertEqual(
                await client.lookup_caller_greeting("+12045550100"),
                CallerLookupResult(CallerLookupOutcome.MATCHED, "Demo Caller"),
            )
            self.assertEqual(
                (await client.lookup_caller_greeting("+12045550199")).outcome,
                CallerLookupOutcome.NOT_FOUND,
            )
            self.assertEqual(
                (await client.lookup_caller_greeting("12045550100")).outcome,
                CallerLookupOutcome.INVALID,
            )

    async def test_unauthenticated_mcp_rejects_non_loopback_endpoints(self):
        for endpoint in (
            "http://example.com:8002/mcp",
            "http://localhost:8002/mcp",
            "http://127.0.0.2:8002/mcp",
            "https://127.0.0.1:8002/mcp",
            "http://127.0.0.1/mcp",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                McpConnectivityClient(endpoint, None, None, auth_mode="disabled")

    async def test_caller_lookup_requires_the_gateway_identity(self):
        store = TableStore(FakeTable())
        store.create_caller("12045550100", "TEST-1", "Demo Caller")
        backend = create_app(store, authorizer=FakeAuthorizer())
        async with backend.router.lifespan_context(backend):
            def client(token):
                return McpConnectivityClient(
                    "https://backend.example/mcp",
                    "api://backend/.default",
                    Credential(token),
                    transport=httpx.ASGITransport(app=backend),
                )

            self.assertEqual(
                await client("gateway-token").lookup_caller_greeting("+12045550100"),
                CallerLookupResult(CallerLookupOutcome.MATCHED, "Demo Caller"),
            )
            for token in ("mcp-token", "operator-token"):
                with self.subTest(token=token):
                    self.assertEqual(
                        (await client(token).lookup_caller_greeting("+12045550100")).outcome,
                        CallerLookupOutcome.DENIED,
                    )

    async def test_caller_lookup_rejects_malformed_results_and_handles_unavailability(self):
        def disconnected(request):
            raise httpx.ConnectError("unavailable", request=request)

        unavailable = McpConnectivityClient(
            "https://backend.example/mcp",
            "api://backend/.default",
            Credential("gateway-token"),
            transport=httpx.MockTransport(disconnected),
        )
        self.assertEqual(
            (await unavailable.lookup_caller_greeting("+12045550100")).outcome,
            CallerLookupOutcome.UNAVAILABLE,
        )

        server = FastMCP("malformed", host="0.0.0.0", stateless_http=True, json_response=True)

        @server.tool(structured_output=True)
        def lookup_caller_greeting(caller_phone: str) -> dict[str, str]:
            return {
                "outcome": "matched",
                "greeting_name": "Demo Caller",
                "callerPhone": caller_phone,
            }

        app = server.streamable_http_app()
        async with app.router.lifespan_context(app):
            client = McpConnectivityClient(
                "http://127.0.0.1:8002/mcp",
                None,
                None,
                auth_mode="disabled",
                transport=httpx.ASGITransport(app=app),
            )
            self.assertEqual(
                (await client.lookup_caller_greeting("+12045550100")).outcome,
                CallerLookupOutcome.INVALID,
            )


if __name__ == "__main__":
    unittest.main()
