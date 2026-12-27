import asyncio
import unittest
from types import SimpleNamespace

import httpx
from azure.core.credentials import AccessToken
from mcp.server.fastmcp import FastMCP

from surecall_backend.api.app import create_app
from surecall_backend.backend.table_store import TableStore
from surecall_gateway.delegation import ConnectivityDelegation, WorkflowDelegation
from surecall_gateway.mcp_client import (
    CallerLookupOutcome,
    CallerLookupResult,
    ConnectivityOutcome,
    McpConnectivityClient,
)
from surecall_gateway.observation_state import ObservationDisposition
from surecall_gateway.workflow import WorkflowPhase
from tests.test_hosted_backend import FakeAuthorizer, FakeTable


class Credential:
    def __init__(self, value):
        self.value = value

    async def get_token(self, *scopes):
        return AccessToken(self.value, 9999999999)

    async def close(self):
        pass


class FakeConnectivity:
    def __init__(self, outcome=ConnectivityOutcome.CONFIRMED):
        self.outcome = outcome
        self.calls = 0
        self.release = None

    async def check(self):
        self.calls += 1
        if self.release is not None:
            await self.release.wait()
        return self.outcome


def transcript(text, start=0, end=500):
    return {
        "type": "session.input_transcript.delta",
        "delta": text,
        "start_ms": start,
        "end_ms": end,
        "boundary_trusted": True,
    }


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

        handler = WorkflowDelegation(workflow, guarded_send)
        event = delegation("one")
        await handler.created(event, None)
        await handler.created(event, None)
        self.assertEqual(attempts, 2)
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
            self.assertEqual(await client.check(), ConnectivityOutcome.CONFIRMED)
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

    async def test_real_mcp_connectivity_and_denied_identity(self):
        store = TableStore(FakeTable())
        store.create_caller("12045550100", "TEST-1", "Demo Caller")
        backend = create_app(store, authorizer=FakeAuthorizer())
        async with backend.router.lifespan_context(backend):
            client = McpConnectivityClient(
                "https://backend.example/mcp",
                "api://backend/.default",
                Credential("mcp-token"),
                transport=httpx.ASGITransport(app=backend),
            )
            self.assertEqual(await client.check(), ConnectivityOutcome.CONFIRMED)
            self.assertEqual(
                (await client.lookup_caller_greeting("+12045550100")).outcome,
                CallerLookupOutcome.DENIED,
            )
            gateway = McpConnectivityClient(
                "https://backend.example/mcp",
                "api://backend/.default",
                Credential("gateway-token"),
                transport=httpx.ASGITransport(app=backend),
            )
            self.assertEqual(
                await gateway.lookup_caller_greeting("+12045550100"),
                CallerLookupResult(CallerLookupOutcome.MATCHED, "Demo Caller"),
            )
            denied = McpConnectivityClient(
                "https://backend.example/mcp",
                "api://backend/.default",
                Credential("operator-token"),
                transport=httpx.ASGITransport(app=backend),
            )
            self.assertEqual(await denied.check(), ConnectivityOutcome.DENIED)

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

    async def test_failed_mcp_results_are_reported_to_the_matching_delegation(self):
        for result_kind in ("tool_error", "unconfirmed_result"):
            with self.subTest(result_kind=result_kind):
                await self._assert_failed_mcp_result(result_kind)

    async def _assert_failed_mcp_result(self, result_kind):
        server = FastMCP("test", host="0.0.0.0", stateless_http=True, json_response=True)
        calls = []

        @server.tool(structured_output=True)
        def check_connectivity() -> dict[str, str]:
            calls.append(result_kind)
            if result_kind == "tool_error":
                raise ValueError("Synthetic tool failure")
            return {"outcome": "confirmed", "message": "Unexpected response"}

        app = server.streamable_http_app()
        async with app.router.lifespan_context(app):
            client = McpConnectivityClient(
                "https://backend.example/mcp",
                "api://backend/.default",
                Credential("mcp-token"),
                transport=httpx.ASGITransport(app=app),
            )
            handler = ConnectivityDelegation(client, settle_seconds=0.01, transcript_timeout=0.2)
            messages = asyncio.Queue()
            handler.transcript(transcript("check backend connection"))
            await handler.created(delegation("failed-check"), messages.put)
            result = await asyncio.wait_for(messages.get(), timeout=1)
            await handler.close()
        self.assertEqual(calls, [result_kind])
        self.assertEqual(result["delegation_id"], "failed-check")
        self.assertEqual(result["content"], "The backend connection check failed.")

    async def test_fragmented_and_late_transcript_triggers_one_confirmed_call(self):
        backend = FakeConnectivity()
        handler = ConnectivityDelegation(backend, settle_seconds=0.01, transcript_timeout=0.2)
        messages = asyncio.Queue()
        await handler.created(delegation("one"), messages.put)
        handler.transcript(transcript("check ", 0, 100))
        handler.transcript(transcript("backend connection", 100, 500))
        result = await asyncio.wait_for(messages.get(), timeout=1)
        self.assertEqual(result["delegation_id"], "one")
        self.assertEqual(result["content"], "The SureCall backend connection is working.")
        await handler.created(delegation("one"), messages.put)
        self.assertEqual(backend.calls, 1)
        self.assertTrue(messages.empty())
        await handler.close()

    async def test_ambiguous_stale_or_reused_transcript_does_not_call_backend(self):
        for text, offset in (
            ("do not check backend connection", 1000),
            ("check backend connection and create an order", 1000),
            ("check backend connection", 20000),
        ):
            backend = FakeConnectivity()
            handler = ConnectivityDelegation(backend, settle_seconds=0.01, transcript_timeout=0.03)
            messages = asyncio.Queue()
            handler.transcript(transcript(text))
            await handler.created(delegation("one", offset), messages.put)
            result = await asyncio.wait_for(messages.get(), timeout=1)
            self.assertEqual(result["content"], "I could not verify the backend connection.")
            self.assertEqual(backend.calls, 0)
            await handler.close()

    async def test_rejected_request_logs_reason_without_transcript(self):
        backend = FakeConnectivity()
        handler = ConnectivityDelegation(backend, settle_seconds=0.01, transcript_timeout=0.03)
        messages = asyncio.Queue()
        handler.transcript(transcript("check the backend connection and a private detail"))
        with self.assertLogs("surecall.gateway", level="INFO") as logs:
            await handler.created(delegation("one"), messages.put)
            await asyncio.wait_for(messages.get(), timeout=1)
            await handler.close()
        self.assertIn("reason=unsupported_request", "\n".join(logs.output))
        self.assertNotIn("private detail", "\n".join(logs.output))
        self.assertEqual(backend.calls, 0)

    async def test_overlapping_delegation_is_not_dispatched(self):
        backend = FakeConnectivity()
        backend.release = asyncio.Event()
        handler = ConnectivityDelegation(backend, settle_seconds=0.01, transcript_timeout=0.2)
        messages = asyncio.Queue()
        handler.transcript(transcript("check backend connection"))
        await handler.created(delegation("one"), messages.put)
        async with asyncio.timeout(1):
            while backend.calls == 0:
                await asyncio.sleep(0.005)
        await handler.created(delegation("two"), messages.put)
        result = await asyncio.wait_for(messages.get(), timeout=1)
        self.assertEqual(result["delegation_id"], "two")
        self.assertEqual(result["content"], "I could not verify the backend connection.")
        backend.release.set()
        self.assertEqual(
            (await asyncio.wait_for(messages.get(), timeout=1))["delegation_id"], "one"
        )
        self.assertEqual(backend.calls, 1)
        await handler.close()

    async def test_cancelled_delegation_does_not_send_a_result(self):
        backend = FakeConnectivity()
        backend.release = asyncio.Event()
        handler = ConnectivityDelegation(backend, settle_seconds=0.01, transcript_timeout=0.2)
        messages = asyncio.Queue()
        handler.transcript(transcript("check backend connection"))
        await handler.created(delegation("one"), messages.put)
        async with asyncio.timeout(1):
            while backend.calls == 0:
                await asyncio.sleep(0.005)
        handler.finished({"delegation_id": "one", "status": "cancelled"})
        await handler.close()
        self.assertTrue(messages.empty())


if __name__ == "__main__":
    unittest.main()
