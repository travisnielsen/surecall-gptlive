import asyncio
import json
import unittest
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from surecall_backend.api.app import create_app
from surecall_backend.backend.table_store import TableStore
from surecall_gateway.call_context import (
    CallContext,
    CallContextBackend,
    CallContextSession,
    CreatedOrder,
    CustomerAddress,
    DuplicateSnapshot,
    OpenOrder,
)
from surecall_gateway.calls import Call
from surecall_gateway.mcp_client import McpConnectivityClient
from surecall_gateway.telemetry import GatewayTelemetry
from tests.test_hosted_backend import FakeAuthorizer, FakeTable


class Credential:
    async def get_token(self, scope):
        return SimpleNamespace(token="gateway-token")

    async def close(self):
        pass


class CallContextBackendTests(unittest.IsolatedAsyncioTestCase):
    def create_client(self, handler):
        mcp = McpConnectivityClient(
            "https://backend.example/mcp",
            "api://backend/.default",
            Credential(),
            transport=httpx.MockTransport(handler),
        )
        return CallContextBackend(mcp)

    async def test_reference_address_validates_private_projection_and_bound_request(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(
                200, json={"streetNumber": "100", "streetName": "Wacker Drive", "city": "Chicago"}
            )

        context = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1)
        reference = await self.create_client(handler).reference_address(context, "provider-call")
        self.assertEqual(reference, CustomerAddress("100", "Wacker Drive", "Chicago"))
        self.assertEqual(repr(reference), "CustomerAddress()")
        with self.assertRaises(FrozenInstanceError):
            reference.city = "Other City"  # type: ignore[misc]
        self.assertEqual(context.revision, 1)
        self.assertEqual(requests[0].url.path, "/api/call-context/reference-address")
        self.assertEqual(requests[0].headers["Authorization"], "Bearer gateway-token")
        self.assertEqual(
            json.loads(requests[0].content),
            {
                "callContextId": context.context_id,
                "providerConnectionId": "provider-call",
                "revision": 1,
            },
        )
        valid = {"streetNumber": "100", "streetName": "Wacker Drive", "city": "Chicago"}
        for payload in (
            None, [], {"streetNumber": "100", "city": "Chicago"},
            {**valid, "callerPhone": "+12045550100"},
            {**valid, "revision": 1},
            {**valid, "streetNumber": 100},
            {**valid, "streetName": None},
            {**valid, "city": True},
            {**valid, "streetNumber": "1" * 21},
            {**valid, "streetName": "a" * 81},
            {**valid, "city": "a" * 81},
            {**valid, "streetName": "Street\n"},
            {**valid, "city": "City\x7f"},
            {**valid, "streetName": "unknown", "city": "N/A"},
            {"streetNumber": "", "streetName": "   ", "city": "..."},
        ):
            with self.subTest(payload=payload):
                client = self.create_client(
                    lambda request, payload=payload: httpx.Response(200, json=payload)
                )
                with self.assertRaises(ValueError):
                    await client.reference_address(context, "provider-call")
        client = self.create_client(lambda request: httpx.Response(403))
        with self.assertRaises(httpx.HTTPStatusError):
            await client.reference_address(context, "provider-call")

    async def test_session_reference_is_cached_private_until_verified_and_cleared_on_close(self):
        context_id, expiry = str(uuid4()), datetime.now(UTC) + timedelta(minutes=10)
        contexts = [CallContext(context_id, expiry, revision) for revision in range(1, 6)]
        reference = CustomerAddress("100", "Wacker Drive", "Chicago")
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = contexts[0]
        backend.reference_address.return_value = reference
        backend.verify_address.side_effect = [(True, contexts[1]), (True, contexts[3])]
        backend.revoke_address.return_value = contexts[2]
        backend.close.side_effect = [TimeoutError(), None]
        call = Call(
            "handle", "event", b"context", 0, connection_id="provider-call",
            greeting_outcome="matched", trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        self.assertIsNone(session.verified_address)
        self.assertIs(await session.reference_address(), reference)
        self.assertIs(await session.reference_address(), reference)
        self.assertIsNone(session.verified_address)
        backend.open.assert_awaited_once()
        backend.reference_address.assert_awaited_once_with(contexts[0], "provider-call")
        self.assertTrue(await session.verify_address(street_number="100", city="Chicago"))
        self.assertIs(session.verified_address, reference)
        with patch("surecall_gateway.call_context.datetime") as clock:
            clock.now.return_value = expiry + timedelta(seconds=1)
            self.assertIsNone(session.verified_address)
            with self.assertRaises(ValueError):
                await session.reference_address()
        session.invalidate_address()
        self.assertIsNone(session.verified_address)
        self.assertIs(await session.reference_address(), reference)
        self.assertTrue(await session.verify_address(street_number="100", city="Chicago"))
        self.assertIs(session.verified_address, reference)
        backend.revoke_address.assert_awaited_once_with(contexts[1], "provider-call")
        backend.reference_address.assert_awaited_once()
        with self.assertRaises(TimeoutError):
            await session.close()
        self.assertIsNone(session.verified_address)
        self.assertIsNone(session._reference_address)
        with self.assertRaises(ValueError):
            await session.reference_address()
        await session.close()
        self.assertIsNone(session._reference_address)

    async def test_session_verified_reference_is_hidden_after_hazard_or_provider_teardown(self):
        for hazard in (False, True):
            with self.subTest(hazard=hazard):
                context = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1)
                reference = CustomerAddress("100", "", "Chicago")
                backend = AsyncMock(spec=CallContextBackend)
                backend.open.return_value = context
                backend.reference_address.return_value = reference
                backend.verify_address.return_value = (
                    True, CallContext(context.context_id, context.expires, 2)
                )
                call = Call(
                    "handle", "event", b"context", 0, connection_id="provider-call",
                    greeting_outcome="matched", trusted_caller_phone="+12045550100",
                )
                session = CallContextSession(call, backend)
                await session.reference_address()
                await session.verify_address(street_number="100", city="Chicago")
                self.assertIs(session.verified_address, reference)
                if hazard:
                    session.mark_hazard()
                else:
                    call.closed.set()
                self.assertIsNone(session.verified_address)
                with self.assertRaises(ValueError):
                    await session.reference_address()
                await session.close()
                self.assertIsNone(session._reference_address)

    async def test_session_reference_failure_retries_and_close_discards_inflight_reference(self):
        entered, release = asyncio.Event(), asyncio.Event()
        backend = AsyncMock(spec=CallContextBackend)
        context = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1)
        backend.open.return_value = context

        async def read_reference(*args):
            entered.set()
            await release.wait()
            return CustomerAddress("100", "", "Chicago")

        backend.reference_address.side_effect = [ValueError("invalid reference-address response")]
        call = Call(
            "handle", "event", b"context", 0, connection_id="provider-call",
            greeting_outcome="matched", trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        with self.assertRaises(ValueError):
            await session.reference_address()
        self.assertIsNone(session.verified_address)
        backend.reference_address.side_effect = read_reference
        pending = asyncio.create_task(session.reference_address())
        await asyncio.wait_for(entered.wait(), 1)
        closing = asyncio.create_task(session.close())
        await asyncio.sleep(0)
        release.set()
        with self.assertRaises(ValueError):
            await pending
        await closing
        self.assertIsNone(session._reference_address)
        self.assertIsNone(session.verified_address)

    async def test_authenticated_open_verify_close_use_bound_context(self):
        context_id, idempotency_key = str(uuid4()), str(uuid4())
        requests = []

        def handler(request):
            requests.append((request.url.path, json.loads(request.content)))
            self.assertEqual(request.headers["Authorization"], "Bearer gateway-token")
            if request.url.path.endswith("/open"):
                return httpx.Response(
                    200,
                    json={
                        "callContextId": context_id,
                        "expires": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
                        "revision": 1,
                    },
                )
            if request.url.path.endswith("/verify-address"):
                return httpx.Response(200, json={"outcome": "verified", "revision": 2})
            return httpx.Response(
                200, json={"outcome": "closed", "revision": 3, "createdOrderId": None}
            )

        client = self.create_client(handler)
        context = await client.open("+12045550100", "provider-call", idempotency_key)
        verified, context = await client.verify_address(
            context, "provider-call", street_number="100", city="Chicago"
        )
        self.assertTrue(verified)
        self.assertEqual(context.revision, 2)
        await client.close(context.context_id, "provider-call")
        self.assertEqual(
            [path for path, _ in requests],
            [
                "/api/call-context/open",
                "/api/call-context/verify-address",
                "/api/call-context/close",
            ],
        )
        self.assertEqual(requests[0][1]["idempotencyKey"], idempotency_key)
        self.assertEqual(requests[1][1]["callContextId"], context_id)
        self.assertEqual(requests[1][1]["providerConnectionId"], "provider-call")
        self.assertEqual(requests[1][1]["revision"], 1)

    async def test_loopback_backend_opens_and_closes_context_without_entra(self):
        store = TableStore(FakeTable())
        store.create_caller(
            "12045550100",
            "TEST-1",
            "Demo Caller",
            streetNumber="100",
            municipality="Chicago",
        )
        app = create_app(store, authorizer=None)
        mcp = McpConnectivityClient(
            "http://127.0.0.1:8002/mcp",
            None,
            None,
            auth_mode="disabled",
            transport=httpx.ASGITransport(app=app),
        )
        backend = CallContextBackend(mcp)
        context = await backend.open("+12045550100", "provider-call", str(uuid4()))
        self.assertEqual(
            await backend.reference_address(context, "provider-call"),
            CustomerAddress("100", "", "Chicago"),
        )
        self.assertEqual(context.revision, 1)
        verified, context = await backend.verify_address(
            context, "provider-call", street_number="100", city="Chicago"
        )
        self.assertTrue(verified)
        await backend.close(context.context_id, "provider-call")

    async def test_close_rejects_a_malformed_order_receipt(self):
        context_id = str(uuid4())

        def handler(request):
            return httpx.Response(
                200,
                json={
                    "outcome": "closed",
                    "revision": 2,
                    "createdOrderId": f"DEMO-{uuid4()}-1",
                },
            )

        client = self.create_client(handler)
        with self.assertRaisesRegex(ValueError, "close receipt"):
            await client.close(context_id, "provider-call")

    async def test_gateway_context_request_propagates_trace_to_backend_without_payload(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        store = TableStore(FakeTable())
        store.create_caller("12045550100", "TEST-1", "Demo Caller")
        app = create_app(store, authorizer=FakeAuthorizer(), tracer=provider.get_tracer("backend"))
        mcp = McpConnectivityClient(
            "https://backend.example/mcp",
            "api://backend/.default",
            Credential(),
            transport=httpx.ASGITransport(app=app),
        )
        telemetry = GatewayTelemetry(provider.get_tracer("gateway"))
        backend = CallContextBackend(mcp, telemetry=telemetry)
        try:
            await backend.open("+12045550100", "provider-call", str(uuid4()))
            spans = {span.name: span for span in exporter.get_finished_spans()}
            self.assertEqual(set(spans), {"gateway.call_context.request", "call_context_request"})
            gateway = spans["gateway.call_context.request"]
            downstream = spans["call_context_request"]
            self.assertEqual(downstream.context.trace_id, gateway.context.trace_id)
            self.assertEqual(downstream.parent.span_id, gateway.context.span_id)
            for span in spans.values():
                self.assertNotIn("12045550100", str(span.attributes))
                self.assertNotIn("provider-call", str(span.attributes))
        finally:
            telemetry.shutdown()
            provider.shutdown()

    async def test_disabled_gateway_telemetry_does_not_propagate_ambient_trace(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "callContextId": str(uuid4()),
                    "expires": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
                    "revision": 1,
                },
            )

        provider = TracerProvider()
        try:
            with provider.get_tracer("test").start_as_current_span("ambient"):
                await self.create_client(handler).open(
                    "+12045550100", "provider-call", str(uuid4())
                )
            self.assertNotIn("traceparent", requests[0].headers)
            self.assertNotIn("baggage", requests[0].headers)
        finally:
            provider.shutdown()

    async def test_denial_and_malformed_response_are_not_success(self):
        client = self.create_client(lambda request: httpx.Response(403))
        with self.assertRaises(httpx.HTTPStatusError):
            await client.open("+12045550100", "provider-call", str(uuid4()))
        client = self.create_client(
            lambda request: httpx.Response(
                200, json={"callContextId": str(uuid4()), "expires": "not-a-date", "revision": 1}
            )
        )
        with self.assertRaises(ValueError):
            await client.open("+12045550100", "provider-call", str(uuid4()))

    async def test_open_orders_validates_records_and_bound_request(self):
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                json=[
                    {
                        "woId": "OP-1", "description": "Light", "status": "OPEN",
                        "createdAt": "2026-01-05T15:00:00+00:00", "updatedAt": None,
                        "notes": "Parts ordered.",
                    },
                ],
            )

        context = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 2)
        client = self.create_client(handler)
        self.assertEqual(
            await client.open_orders(context, "provider-call"),
            (OpenOrder(
                "OP-1", "Light", "OPEN", datetime(2026, 1, 5, 15, tzinfo=UTC), None,
                "Parts ordered.",
            ),),
        )
        self.assertEqual(requests[0]["callContextId"], context.context_id)
        self.assertEqual(requests[0]["providerConnectionId"], "provider-call")
        self.assertEqual(requests[0]["revision"], 2)
        bad = self.create_client(
            lambda request: httpx.Response(
                200,
                json=[
                    {
                        "woId": "OP-1", "description": description, "status": "OPEN",
                        "createdAt": None, "updatedAt": None, "notes": "",
                    }
                    for description in ("Light", "Other")
                ],
            )
        )
        with self.assertRaises(ValueError):
            await bad.open_orders(context, "provider-call")

    async def test_authenticated_intake_operations_preserve_revisions(self):
        requests = []
        snapshot_id = str(uuid4())

        def handler(request):
            payload = json.loads(request.content)
            path = request.url.path.rsplit("/", 1)[-1]
            requests.append((path, payload))
            self.assertEqual(request.headers["Authorization"], "Bearer gateway-token")
            revision = payload["revision"] + 1
            results = {
                "issue": {"revision": revision, "issue_revision": 1, "safety_revision": 1},
                "safety-question": {"revision": revision, "safety_revision": 2},
                "safety-clearance": {"revision": revision, "safety_revision": 3},
                "duplicate-snapshot": {
                    "revision": revision,
                    "snapshot": snapshot_id,
                    "orders": [{
                        "woId": "OP-1", "description": "Light", "status": "OPEN",
                        "createdAt": None, "updatedAt": None, "notes": "",
                    }],
                },
                "duplicate-result": {"revision": revision},
                "review": {"revision": revision},
                "text-choice": {"revision": revision},
                "create-order": {"outcome": "confirmed", "woId": "DEMO-1", "status": "OPEN"},
            }
            return httpx.Response(200, json=results[path])

        client = self.create_client(handler)
        context = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1)
        context, issue = await client.set_issue(context, "provider-call", "Broken light")
        context = await client.safety_event(
            context, "provider-call", issue_revision=issue, sequence=10, clearance=False
        )
        context = await client.safety_event(
            context, "provider-call", issue_revision=issue, sequence=20, clearance=True
        )
        context, snapshot = await client.duplicate_snapshot(context, "provider-call", issue)
        self.assertEqual(
            snapshot, DuplicateSnapshot(snapshot_id, (OpenOrder("OP-1", "Light", "OPEN"),))
        )
        context = await client.duplicate_result(
            context, "provider-call", issue, snapshot.snapshot_id, "clear"
        )
        context = await client.review(context, "provider-call", issue, 30, 40)
        context = await client.text_choice(context, "provider-call", issue, 50, 60, False)
        order = await client.create_order(context, "provider-call", issue)
        self.assertEqual(order, CreatedOrder("DEMO-1", "OPEN"))
        self.assertEqual([body["revision"] for _, body in requests], list(range(1, 9)))
        self.assertTrue(all(body["callContextId"] == context.context_id for _, body in requests))
        self.assertEqual(requests[-2][1]["accept"], False)

    async def test_session_intake_through_real_backend_api(self):
        store = TableStore(FakeTable())
        store.create_caller(
            "12045550100",
            "TEST-1",
            "Demo Caller",
            streetNumber="100",
            streetName="Wacker Drive",
            municipality="Chicago",
        )
        app = create_app(store, authorizer=FakeAuthorizer())
        mcp = McpConnectivityClient(
            "https://backend.example/mcp",
            "api://backend/.default",
            Credential(),
            transport=httpx.ASGITransport(app=app),
        )
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, CallContextBackend(mcp))
        await session.open()
        issue = await session.set_issue("Broken elevator light")
        await session.safety_event(issue, 10, clearance=False)
        await session.safety_event(issue, 20, clearance=True)
        self.assertTrue(await session.verify_address(street_number="100", city="Chicago"))
        snapshot = await session.duplicate_snapshot(issue)
        self.assertEqual(snapshot.orders, ())
        await session.duplicate_result(issue, snapshot.snapshot_id, "clear")
        await session.review(issue, 30, 40)
        await session.text_choice(issue, 50, 60, False)
        order = await session.create_order(issue)
        self.assertEqual(order.status, "RECEPCIONADO")
        self.assertEqual(len(store.list_orders()), 1)
        await session.close()

    async def test_intake_rejects_malformed_or_stale_response(self):
        context = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 2)
        client = self.create_client(
            lambda request: httpx.Response(
                200, json={"revision": 2, "issue_revision": 1, "safety_revision": 1}
            )
        )
        with self.assertRaises(ValueError):
            await client.set_issue(context, "provider-call", "Light")
        client = self.create_client(
            lambda request: httpx.Response(
                200, json={"revision": 3, "snapshot": str(uuid4()), "orders": [{}]}
            )
        )
        with self.assertRaises(ValueError):
            await client.duplicate_snapshot(context, "provider-call", 1)
        client = self.create_client(
            lambda request: httpx.Response(
                200, json={"outcome": "confirmed", "woId": "", "status": "OPEN"}
            )
        )
        with self.assertRaises(ValueError):
            await client.create_order(context, "provider-call", 1)

    async def test_hazard_latch_requires_valid_backend_acknowledgement(self):
        context_id = str(uuid4())
        client = self.create_client(
            lambda request: httpx.Response(200, json={"outcome": "latched", "revision": 2})
        )
        await client.latch_hazard(context_id, "provider-call")
        malformed = self.create_client(
            lambda request: httpx.Response(200, json={"outcome": "latched", "revision": True})
        )
        with self.assertRaises(ValueError):
            await malformed.latch_hazard(context_id, "provider-call")

    async def test_address_revocation_requires_a_valid_revision(self):
        context = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 2)
        client = self.create_client(
            lambda request: httpx.Response(200, json={"outcome": "revoked", "revision": 3})
        )
        self.assertEqual((await client.revoke_address(context, "provider-call")).revision, 3)
        invalid = self.create_client(
            lambda request: httpx.Response(200, json={"outcome": "revoked", "revision": 2})
        )
        with self.assertRaises(ValueError):
            await invalid.revoke_address(context, "provider-call")

    async def test_rejects_nonlocal_backend_or_invalid_call_identity(self):
        with self.assertRaises(ValueError):
            McpConnectivityClient("http://example.com:8000/mcp", None, None, auth_mode="disabled")
        client = self.create_client(lambda request: self.fail("unexpected network request"))
        with self.assertRaises(ValueError):
            await client.open("+12045550100", "bad\nconnection", str(uuid4()))
        with self.assertRaises(ValueError):
            await client.open("12045550100", "provider-call", str(uuid4()))

    async def test_close_reconciles_an_uncertain_open_using_same_idempotency_key(self):
        context = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.side_effect = [TimeoutError(), context]
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        with self.assertRaises(TimeoutError):
            await session.open()
        call.closed.set()
        await session.close()
        self.assertEqual(backend.open.call_args_list[0], backend.open.call_args_list[1])
        backend.close.assert_awaited_once_with(context.context_id, "provider-call")
        await session.close()
        backend.close.assert_awaited_once()

    async def test_uncertain_intake_requires_reconciliation_and_a_new_issue(self):
        context_id = str(uuid4())
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(context_id, expiry, 1)
        reconciled = CallContext(context_id, expiry, 2)
        reset = CallContext(context_id, expiry, 3)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.side_effect = [first, reconciled]
        backend.set_issue.side_effect = [TimeoutError(), (reset, 2)]
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        with self.assertRaises(TimeoutError):
            await session.set_issue("Broken light")
        with self.assertRaises(ValueError):
            await session.set_issue("Broken light")
        await session.reconcile()
        with self.assertRaises(ValueError):
            await session.safety_event(1, 10, clearance=False)
        self.assertEqual(await session.set_issue("Broken light"), 2)
        backend.set_issue.assert_awaited_with(reconciled, "provider-call", "Broken light")

    async def test_uncertain_order_creation_retries_same_revision_before_new_issue(self):
        context_id = str(uuid4())
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(context_id, expiry, 1)
        verified = CallContext(context_id, expiry, 2)
        created = CallContext(context_id, expiry, 3)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.side_effect = [first, created]
        backend.verify_address.return_value = (True, verified)
        backend.create_order.side_effect = [TimeoutError(), CreatedOrder("DEMO-1", "OPEN")]
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        await session.verify_address(street_number="100", city="Chicago")
        with self.assertRaises(TimeoutError):
            await session.create_order(1)
        with self.assertRaises(ValueError):
            await session.set_issue("Another issue")
        with self.assertRaises(ValueError):
            await session.create_order(2)
        self.assertEqual(await session.create_order(1), CreatedOrder("DEMO-1", "OPEN"))
        self.assertEqual(
            backend.create_order.call_args_list[0], backend.create_order.call_args_list[1]
        )
        with self.assertRaises(ValueError):
            await session.create_order(1)

    async def test_address_change_during_intake_discards_result_and_requires_reset(self):
        context_id = str(uuid4())
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first, updated = CallContext(context_id, expiry, 1), CallContext(context_id, expiry, 2)
        entered, release = asyncio.Event(), asyncio.Event()
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first

        async def set_issue(*args):
            entered.set()
            await release.wait()
            return updated, 1

        backend.set_issue.side_effect = set_issue
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        task = asyncio.create_task(session.set_issue("Broken light"))
        await asyncio.wait_for(entered.wait(), 1)
        session.invalidate_address()
        release.set()
        with self.assertRaises(ValueError):
            await task
        with self.assertRaises(ValueError):
            await session.safety_event(1, 10, clearance=False)

    async def test_closed_call_cannot_use_an_inflight_open_result(self):
        entered, release = asyncio.Event(), asyncio.Event()
        context = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1)
        backend = AsyncMock(spec=CallContextBackend)

        async def open_context(*args):
            entered.set()
            await release.wait()
            return context

        backend.open.side_effect = open_context
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        opening = asyncio.create_task(session.open())
        await asyncio.wait_for(entered.wait(), 1)
        call.closed.set()
        release.set()
        with self.assertRaises(ValueError):
            await opening
        await session.close()
        backend.close.assert_awaited_once_with(context.context_id, "provider-call")

    async def test_uncertain_verification_requires_reconciliation_and_a_fresh_check(self):
        context_id = str(uuid4())
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first, reconciled, revoked, verified = (
            CallContext(context_id, expiry, 1),
            CallContext(context_id, expiry, 2),
            CallContext(context_id, expiry, 3),
            CallContext(context_id, expiry, 4),
        )
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.side_effect = [first, reconciled]
        backend.revoke_address.return_value = revoked
        backend.verify_address.side_effect = [TimeoutError(), (True, verified)]
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        with self.assertRaises(TimeoutError):
            await session.verify_address(street_number="100", city="Chicago")
        with self.assertRaisesRegex(ValueError, "requires reconciliation"):
            await session.verify_address(street_number="100", city="Chicago")
        self.assertEqual(await session.reconcile(), reconciled)
        with self.assertRaises(ValueError):
            await session.open_orders()
        self.assertTrue(await session.verify_address(street_number="100", city="Chicago"))
        backend.revoke_address.assert_awaited_once_with(reconciled, "provider-call")
        self.assertEqual(backend.verify_address.call_args_list[1].args[0], revoked)
        backend.open_orders.return_value = (OpenOrder("OP-1", "Light", "OPEN"),)
        self.assertEqual(await session.open_orders(), (OpenOrder("OP-1", "Light", "OPEN"),))
        await session.close()

    async def test_failed_close_does_not_allow_new_status_work(self):
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        verified = CallContext(first.context_id, expiry, 2)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, verified)
        backend.close.side_effect = [TimeoutError(), None]
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        await session.verify_address(street_number="100", city="Chicago")
        with self.assertRaises(TimeoutError):
            await session.close()
        with self.assertRaises(ValueError):
            await session.open_orders()
        with self.assertRaises(ValueError):
            await session.reconcile()
        await session.close()
        self.assertEqual(backend.close.await_count, 2)

    async def test_hazard_preempts_inflight_verification_without_waiting_for_its_lock(self):
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        verified = CallContext(first.context_id, expiry, 2)
        entered, release = asyncio.Event(), asyncio.Event()
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first

        async def verify(*args, **kwargs):
            entered.set()
            await release.wait()
            return True, verified

        backend.verify_address.side_effect = verify
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        pending = asyncio.create_task(session.verify_address(street_number="100", city="Chicago"))
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(session.latch_hazard(), 1)
        backend.latch_hazard.assert_awaited_once_with(first.context_id, "provider-call")
        release.set()
        with self.assertRaises(ValueError):
            await pending
        with self.assertRaises(ValueError):
            await session.open_orders()
        await session.close()

    async def test_hazard_during_open_latches_context_when_open_finishes(self):
        entered, release = asyncio.Event(), asyncio.Event()
        context = CallContext(str(uuid4()), datetime.now(UTC) + timedelta(minutes=10), 1)
        backend = AsyncMock(spec=CallContextBackend)

        async def open_context(*args):
            entered.set()
            await release.wait()
            return context

        backend.open.side_effect = open_context
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        pending = asyncio.create_task(session.open())
        await asyncio.wait_for(entered.wait(), 1)
        with self.assertRaises(ValueError):
            await session.latch_hazard()
        release.set()
        with self.assertRaises(ValueError):
            await pending
        backend.latch_hazard.assert_awaited_once_with(context.context_id, "provider-call")
        await session.close()

    async def test_address_change_suppresses_an_inflight_status_result(self):
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        verified = CallContext(first.context_id, expiry, 2)
        entered, release = asyncio.Event(), asyncio.Event()
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, verified)

        async def open_orders(*args):
            entered.set()
            await release.wait()
            return (OpenOrder("OP-1", "Light", "OPEN"),)

        backend.open_orders.side_effect = open_orders
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        await session.verify_address(street_number="100", city="Chicago")
        pending = asyncio.create_task(session.open_orders())
        await asyncio.wait_for(entered.wait(), 1)
        session.invalidate_address()
        release.set()
        with self.assertRaises(ValueError):
            await pending
        with self.assertRaises(ValueError):
            await session.open_orders()
        await session.close()

    async def test_close_preempts_an_inflight_status_result(self):
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        verified = CallContext(first.context_id, expiry, 2)
        entered, release = asyncio.Event(), asyncio.Event()
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (True, verified)

        async def open_orders(*args):
            entered.set()
            await release.wait()
            return (OpenOrder("OP-1", "Light", "OPEN"),)

        backend.open_orders.side_effect = open_orders
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        await session.verify_address(street_number="100", city="Chicago")
        pending = asyncio.create_task(session.open_orders())
        await asyncio.wait_for(entered.wait(), 1)
        closing = asyncio.create_task(session.close())
        await asyncio.sleep(0)
        release.set()
        with self.assertRaises(ValueError):
            await pending
        await closing
        backend.close.assert_awaited_once()

    async def test_close_during_order_creation_reconciles_the_remote_commit(self):
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (
            True,
            CallContext(first.context_id, expiry, 2),
        )
        entered, release = asyncio.Event(), asyncio.Event()

        async def create_result(*args):
            entered.set()
            await release.wait()
            return CreatedOrder("OP-CLOSE", "OPEN")

        backend.create_order = AsyncMock(side_effect=create_result)
        backend.close.return_value = "OP-CLOSE"
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        await session.verify_address(street_number="100", city="Chicago")
        creation = asyncio.create_task(session.create_order(1))
        await asyncio.wait_for(entered.wait(), 1)
        closing = asyncio.create_task(session.close())
        await asyncio.sleep(0)
        release.set()
        with self.assertRaises(ValueError):
            await creation
        self.assertEqual(await closing, "OP-CLOSE")
        backend.close.assert_awaited()
        with self.assertRaises(ValueError):
            await session.open_orders()

    async def test_close_during_uncertain_order_creation_preserves_reconciliation_fence(self):
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (
            True,
            CallContext(first.context_id, expiry, 2),
        )
        entered, release = asyncio.Event(), asyncio.Event()

        async def uncertain_create(*args):
            entered.set()
            await release.wait()
            raise TimeoutError()

        backend.create_order = AsyncMock(side_effect=uncertain_create)
        backend.close.return_value = "OP-CLOSE"
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        await session.verify_address(street_number="100", city="Chicago")
        creation = asyncio.create_task(session.create_order(1))
        await asyncio.wait_for(entered.wait(), 1)
        closing = asyncio.create_task(session.close())
        await asyncio.sleep(0)
        release.set()
        with self.assertRaises(TimeoutError):
            await creation
        self.assertEqual(await closing, "OP-CLOSE")
        backend.close.assert_awaited_once_with(first.context_id, "provider-call")
        with self.assertRaises(ValueError):
            await session.reconcile()

    async def test_close_while_refreshing_created_order_reconciles_pending_result(self):
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        entered, release = asyncio.Event(), asyncio.Event()
        backend = AsyncMock(spec=CallContextBackend)
        backend.verify_address.return_value = (True, CallContext(first.context_id, expiry, 2))
        backend.create_order.return_value = CreatedOrder("OP-CLOSE", "OPEN")
        backend.close.return_value = "OP-CLOSE"

        async def open_context(*args):
            if backend.open.await_count == 1:
                return first
            entered.set()
            await release.wait()
            return CallContext(first.context_id, expiry, 3)

        backend.open.side_effect = open_context
        call = Call(
            "handle", "event", b"context", 0, connection_id="provider-call",
            greeting_outcome="matched", trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        await session.verify_address(street_number="100", city="Chicago")
        creation = asyncio.create_task(session.create_order(1))
        await asyncio.wait_for(entered.wait(), 1)
        closing = asyncio.create_task(session.close())
        await asyncio.sleep(0)
        with self.assertLogs("surecall.gateway", level="WARNING") as captured:
            release.set()
            with self.assertRaises(ValueError):
                await creation
            self.assertEqual(await closing, "OP-CLOSE")
        self.assertIn("Pending order creation reconciled", captured.output[0])

    async def test_failed_close_retains_pending_order_for_retry(self):
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.verify_address.return_value = (
            True,
            CallContext(first.context_id, expiry, 2),
        )
        backend.create_order.side_effect = TimeoutError("create outcome unknown")
        backend.close.side_effect = [TimeoutError("close outcome unknown"), "OP-CLOSE"]
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        await session.verify_address(street_number="100", city="Chicago")
        with self.assertRaises(TimeoutError):
            await session.create_order(1)
        with self.assertRaises(TimeoutError):
            await session.close()
        self.assertEqual(await session.close(), "OP-CLOSE")
        self.assertEqual(backend.create_order.await_count, 1)
        self.assertEqual(backend.close.await_count, 2)

    async def test_uncertain_revocation_blocks_status_until_reconciled_and_reverified(self):
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        verified = CallContext(first.context_id, expiry, 2)
        reconciled = CallContext(first.context_id, expiry, 3)
        revoked = CallContext(first.context_id, expiry, 4)
        reverified = CallContext(first.context_id, expiry, 5)
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.side_effect = [first, reconciled]
        backend.verify_address.side_effect = [(True, verified), (True, reverified)]
        backend.revoke_address.side_effect = [TimeoutError(), revoked]
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        await session.verify_address(street_number="100", city="Chicago")
        with self.assertRaises(TimeoutError):
            await session.revoke_address()
        with self.assertRaises(ValueError):
            await session.open_orders()
        with self.assertRaisesRegex(ValueError, "requires reconciliation"):
            await session.verify_address(street_number="100", city="Chicago")
        await session.reconcile()
        with self.assertRaises(ValueError):
            await session.open_orders()
        await session.verify_address(street_number="100", city="Chicago")
        self.assertEqual(backend.revoke_address.await_count, 2)
        await session.close()

    async def test_invalidation_revokes_a_verification_that_finishes_in_flight(self):
        expiry = datetime.now(UTC) + timedelta(minutes=10)
        first = CallContext(str(uuid4()), expiry, 1)
        verified = CallContext(first.context_id, expiry, 2)
        revoked = CallContext(first.context_id, expiry, 3)
        entered, release = asyncio.Event(), asyncio.Event()
        backend = AsyncMock(spec=CallContextBackend)
        backend.open.return_value = first
        backend.revoke_address.return_value = revoked

        async def verify(*args, **kwargs):
            entered.set()
            await release.wait()
            return True, verified

        backend.verify_address.side_effect = verify
        call = Call(
            "handle",
            "event",
            b"context",
            0,
            connection_id="provider-call",
            greeting_outcome="matched",
            trusted_caller_phone="+12045550100",
        )
        session = CallContextSession(call, backend)
        await session.open()
        verification = asyncio.create_task(
            session.verify_address(street_number="100", city="Chicago")
        )
        await asyncio.wait_for(entered.wait(), 1)
        session.invalidate_address()
        revocation = asyncio.create_task(session.revoke_invalidated_address())
        release.set()
        with self.assertRaises(ValueError):
            await verification
        await revocation
        backend.revoke_address.assert_awaited_once_with(verified, "provider-call")
        with self.assertRaises(ValueError):
            await session.open_orders()
        await session.close()
