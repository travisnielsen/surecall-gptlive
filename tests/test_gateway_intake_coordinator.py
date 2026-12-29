import asyncio
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from surecall_backend.api.app import create_app
from surecall_backend.backend.table_store import TableStore, Unavailable
from surecall_gateway.address_facts import AddressCandidate
from surecall_gateway.call_context import CallContextBackend, CallContextSession
from surecall_gateway.calls import Call
from surecall_gateway.intake import DuplicateResult, IntakeDraft
from surecall_gateway.intake_coordinator import IntakeCoordinator, StaleIntakeResult
from surecall_gateway.mcp_client import McpConnectivityClient
from surecall_gateway.observation_state import ObservationDisposition
from surecall_gateway.order_matcher import OrderMatch, OrderMatcher
from surecall_gateway.semantic import SemanticInferenceError
from surecall_gateway.transcript_observer import ObservationRevision
from surecall_gateway.workflow import CallWorkflow, WorkflowPhase, WorkflowSnapshot
from tests.test_gateway_call_context import Credential
from tests.test_hosted_backend import FakeAuthorizer, FakeTable


class IntakeCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = TableStore(FakeTable())
        self.store.create_caller(
            "12045550100", "TEST-1", "Demo Caller",
            streetNumber="100", streetName="Wacker Drive", municipality="Chicago",
        )
        app = create_app(self.store, authorizer=FakeAuthorizer())
        mcp = McpConnectivityClient(
            "https://backend.example/mcp", "api://backend/.default", Credential(),
            transport=httpx.ASGITransport(app=app),
        )
        self.call = Call(
            "handle", "event", b"context", 0, connection_id="provider-call",
            greeting_outcome="matched", trusted_caller_phone="+12045550100",
        )
        self.context = CallContextSession(self.call, CallContextBackend(mcp))
        self.draft = IntakeDraft()
        self.draft.update_description("Broken light")
        self.draft.question_observed(1, sequence=10)
        self.draft.answer_safety(1, sequence=20, no_danger=True)
        self.workflow = MagicMock(spec=CallWorkflow)
        self.workflow.record_duplicate = AsyncMock()
        self.matcher = AsyncMock(spec=OrderMatcher)
        self.matcher.match.return_value = OrderMatch(outcome="no_match", matched_order_ids=[])
        self.coordinator = IntakeCoordinator(self.workflow, self.context, self.matcher)
        self.snapshot = WorkflowSnapshot(
            self.call.diagnostic_id, WorkflowPhase.INTAKE, ObservationRevision(1, 1, 1),
            ObservationDisposition.CONTINUE, 1, 0, None, self.draft.snapshot,
            AddressCandidate("100", "", "Chicago", ("turn-1",), frozenset()),
        )
        self.workflow.snapshot = self.snapshot

    async def asyncTearDown(self):
        await self.context.close()

    def update_snapshot(self):
        self.snapshot = replace(
            self.snapshot, intake=self.draft.snapshot, change_number=self.snapshot.change_number + 1
        )
        self.workflow.snapshot = self.snapshot
        return self.snapshot

    async def test_full_bound_intake_requires_recorded_review_and_text_choice(self):
        self.assertEqual(
            await self.coordinator.check_duplicates(self.snapshot), DuplicateResult.CLEAR
        )
        self.workflow.record_duplicate.assert_awaited_once_with(
            self.snapshot.revision, DuplicateResult.CLEAR
        )
        self.draft.record_duplicate(1, DuplicateResult.CLEAR)
        self.draft.review_observed(1, sequence=30)
        self.draft.approve(1, sequence=40)
        snapshot = self.update_snapshot()
        with self.assertRaises(ValueError):
            await self.coordinator.create(snapshot)
        await self.coordinator.record_review(snapshot)
        await self.coordinator.record_review(snapshot)
        self.draft.text_offer_observed(1, sequence=50)
        self.draft.choose_text_updates(1, sequence=60, accept=False)
        snapshot = self.update_snapshot()
        await self.coordinator.record_text_choice(snapshot)
        order = await self.coordinator.create(snapshot)
        self.assertEqual(order.status, "RECEPCIONADO")
        self.assertEqual(await self.coordinator.create(snapshot), order)
        self.assertEqual(len(self.store.list_orders()), 1)

    async def test_stale_match_is_not_recorded_or_used(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def match(source):
            entered.set()
            await release.wait()
            return OrderMatch(outcome="no_match", matched_order_ids=[])

        self.matcher.match.side_effect = match
        task = asyncio.create_task(self.coordinator.check_duplicates(self.snapshot))
        await asyncio.wait_for(entered.wait(), 1)
        self.workflow.snapshot = replace(self.snapshot, change_number=2)
        release.set()
        with self.assertRaises(StaleIntakeResult):
            await task
        self.workflow.record_duplicate.assert_not_awaited()
        self.assertEqual(self.store.list_orders(), [])

    async def test_persistence_failure_is_not_confirmed_and_retry_is_idempotent(self):
        await self.coordinator.check_duplicates(self.snapshot)
        self.draft.record_duplicate(1, DuplicateResult.CLEAR)
        self.draft.review_observed(1, sequence=30)
        self.draft.approve(1, sequence=40)
        await self.coordinator.record_review(self.update_snapshot())
        self.draft.text_offer_observed(1, sequence=50)
        self.draft.choose_text_updates(1, sequence=60, accept=True)
        snapshot = self.update_snapshot()
        await self.coordinator.record_text_choice(snapshot)

        with patch.object(self.store, "create_bound_order", side_effect=Unavailable("storage")):
            with self.assertRaises(httpx.HTTPStatusError):
                await self.coordinator.create(snapshot)
        self.assertEqual(self.store.list_orders(), [])
        order = await self.coordinator.create(snapshot)
        self.assertEqual(await self.coordinator.create(snapshot), order)
        self.assertEqual(len(self.store.list_orders()), 1)

    async def test_lost_create_response_is_reconciled_by_close_without_retrying_create(self):
        await self.coordinator.check_duplicates(self.snapshot)
        self.draft.record_duplicate(1, DuplicateResult.CLEAR)
        self.draft.review_observed(1, sequence=30)
        self.draft.approve(1, sequence=40)
        await self.coordinator.record_review(self.update_snapshot())
        self.draft.text_offer_observed(1, sequence=50)
        self.draft.choose_text_updates(1, sequence=60, accept=True)
        snapshot = self.update_snapshot()
        await self.coordinator.record_text_choice(snapshot)
        original_create = self.context._backend.create_order

        async def create_then_timeout(*args):
            await original_create(*args)
            raise TimeoutError("response lost after commit")

        with patch.object(self.context._backend, "create_order", side_effect=create_then_timeout):
            with self.assertRaises(TimeoutError):
                await self.coordinator.create(snapshot)

        original_close = self.context._backend.close

        async def close_then_timeout(*args):
            await original_close(*args)
            raise TimeoutError("close response lost")

        with patch.object(self.context._backend, "close", side_effect=close_then_timeout):
            with self.assertRaises(TimeoutError):
                await self.context.close()
        receipt = await self.context.close()
        orders = self.store.list_orders()
        self.assertEqual(len(orders), 1)
        self.assertEqual(receipt, orders[0]["woId"])
        self.assertEqual(await self.context.close(), receipt)

    async def test_confirmed_duplicate_blocks_review_and_creation(self):
        self.store.create_operator_order("12045550100", "10000001", "Broken light", "OPEN")
        self.matcher.match.return_value = OrderMatch(
            outcome="match", matched_order_ids=["10000001"]
        )
        self.assertEqual(
            await self.coordinator.check_duplicates(self.snapshot), DuplicateResult.DUPLICATE
        )
        self.draft.record_duplicate(1, DuplicateResult.DUPLICATE)
        snapshot = self.update_snapshot()
        with self.assertRaises(ValueError):
            await self.coordinator.record_review(snapshot)
        with self.assertRaises(ValueError):
            await self.coordinator.create(snapshot)
        self.assertEqual(len(self.store.list_orders()), 1)

    async def test_unavailable_duplicate_matcher_blocks_creation(self):
        self.matcher.match.side_effect = SemanticInferenceError("synthetic failure")
        with self.assertRaises(SemanticInferenceError):
            await self.coordinator.check_duplicates(self.snapshot)
        self.assertFalse(self.coordinator.is_bound(self.snapshot))
        with self.assertRaises(ValueError):
            await self.coordinator.create(self.snapshot)
        self.assertEqual(self.store.list_orders(), [])

    async def test_ambiguous_duplicate_result_blocks_creation(self):
        self.matcher.match.return_value = OrderMatch(outcome="ambiguous", matched_order_ids=[])
        self.assertEqual(
            await self.coordinator.check_duplicates(self.snapshot), DuplicateResult.UNKNOWN
        )
        self.workflow.record_duplicate.assert_awaited_once_with(
            self.snapshot.revision, DuplicateResult.UNKNOWN
        )
        with self.assertRaises(ValueError):
            await self.coordinator.create(self.snapshot)
        self.assertEqual(self.store.list_orders(), [])
