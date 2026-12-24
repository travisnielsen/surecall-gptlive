import copy
import io
import json
import logging
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from azure.core import MatchConditions
from azure.core.credentials import AzureNamedKeyCredential
from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
    ServiceResponseError,
)
from azure.data.tables import TableClient, TableErrorCode, TableServiceClient, UpdateMode
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from surecall_backend.api.app import app_from_environment, create_app
from surecall_backend.api.local import main as start_local_mcp
from surecall_backend.backend.table_store import Conflict, TableStore, Unavailable
from surecall_backend.diagnostics import configure_logging


class LocalMcpCommandTests(unittest.TestCase):
    def test_requires_environment_file(self):
        with TemporaryDirectory() as directory:
            missing = Path(directory) / ".env"
            with patch("surecall_backend.api.local.Path", return_value=missing):
                with self.assertRaisesRegex(FileNotFoundError, "Create .env"):
                    start_local_mcp()

    def test_starts_on_loopback_without_trusting_proxy_headers(self):
        with TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.touch()
            with (
                patch("surecall_backend.api.local.Path", return_value=env_file),
                patch("surecall_backend.api.local.uvicorn.run") as run,
            ):
                start_local_mcp()

        run.assert_called_once_with(
            "surecall_backend.api.app:app_from_environment",
            factory=True,
            host="127.0.0.1",
            port=8000,
            env_file=str(env_file),
            access_log=False,
            proxy_headers=False,
        )


class Entity(dict):
    def __init__(self, value, etag):
        super().__init__(copy.deepcopy(value))
        self.metadata = {"etag": etag}


class FakeTable:
    def __init__(self):
        self.rows = {}
        self.lock = threading.RLock()
        self.sequence = 0

    def get_entity(self, partition, key):
        with self.lock:
            row = self.rows.get((partition, key))
            if row is None:
                error = ResourceNotFoundError()
                error.error_code = TableErrorCode.ENTITY_NOT_FOUND
                raise error
            return Entity(*row)

    def create_entity(self, entity):
        with self.lock:
            key = (entity["PartitionKey"], entity["RowKey"])
            if key in self.rows:
                raise ResourceExistsError()
            self.sequence += 1
            self.rows[key] = (dict(entity), str(self.sequence))

    def update_entity(self, entity, *, etag, **_):
        with self.lock:
            key = (entity["PartitionKey"], entity["RowKey"])
            if key not in self.rows or self.rows[key][1] != etag:
                raise ResourceModifiedError()
            self.sequence += 1
            self.rows[key] = (dict(entity), str(self.sequence))

    def query_entities(self, _, parameters):
        with self.lock:
            return [
                Entity(value, etag)
                for (partition, key), (value, etag) in self.rows.items()
                if partition == parameters["partition"]
                and parameters["start"] <= key < parameters["end"]
                and all(
                    value.get(field) == parameters[name]
                    for field, name in (("unit", "unit"), ("callerPhone", "phone"))
                    if name in parameters
                )
            ]

    def submit_transaction(self, operations):
        with self.lock:
            for operation in operations:
                action, entity = operation[:2]
                key = (entity["PartitionKey"], entity["RowKey"])
                if action == "create" and key in self.rows:
                    raise ResourceExistsError()
                if action in {"update", "delete"} and (
                    key not in self.rows or self.rows[key][1] != operation[2]["etag"]
                ):
                    raise ResourceModifiedError()
            for operation in operations:
                action, entity = operation[:2]
                if action == "create":
                    self.create_entity(entity)
                elif action == "update":
                    self.update_entity(entity, etag=operation[2]["etag"])
                elif action == "delete":
                    del self.rows[(entity["PartitionKey"], entity["RowKey"])]


class FakeAuthorizer:
    def authorize(self, header, *, mcp):
        if header not in {"Bearer operator-token", "Bearer mcp-token", "Bearer gateway-token"}:
            return 401
        if (header != "Bearer operator-token") != mcp:
            return 403
        return 200

    def authorize_gateway(self, header):
        return 200 if header == "Bearer gateway-token" else 403


class HostedStoreTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        self.store = TableStore(self.table)
        self.store.create_caller("12045550100", "TEST-1", "Demo Caller")
        self.store.arm(15)

    def ready(self):
        issue = self.store.set_issue("12045550100", "TEST-1", "Door fault")
        safety = self.store.record_safety(issue["issue_revision"], True)
        return issue["issue_revision"], safety["safety_revision"]

    def test_create_requires_current_safety_and_is_idempotent_after_restart(self):
        issue = self.store.set_issue("12045550100", "TEST-1", "Door fault")
        with self.assertRaises(Conflict):
            self.store.create_order(issue["issue_revision"], 1)
        safety = self.store.record_safety(issue["issue_revision"], True)
        first = self.store.create_order(issue["issue_revision"], safety["safety_revision"])
        reopened = TableStore(self.table)
        again = reopened.create_order(issue["issue_revision"], safety["safety_revision"])
        self.assertEqual(first, again)
        order_id = first["order"]["woId"]
        self.assertEqual(reopened.caller_history("12045550100")[0]["workOrders"], [order_id])
        self.assertEqual(reopened.get_order(order_id)["status"], "RECEPCIONADO")
        repeated_issue = reopened.set_issue("12045550100", "TEST-1", "Door fault")
        self.assertEqual(repeated_issue["issue_revision"], issue["issue_revision"])
        self.assertEqual(
            reopened.create_order(issue["issue_revision"], safety["safety_revision"]), first
        )

    def test_hazard_and_issue_revision_block_creation(self):
        issue, safety = self.ready()
        self.store.report_hazard()
        with self.assertRaises(Conflict):
            self.store.create_order(issue, safety)
        self.store.arm(15)
        self.store.set_issue("12045550100", "TEST-1", "Other fault")
        with self.assertRaises(Conflict):
            self.store.create_order(issue, safety)

    def test_unsafe_response_latches_hazard(self):
        issue = self.store.set_issue("12045550100", "TEST-1", "Door fault")
        result = self.store.record_safety(issue["issue_revision"], False)
        self.assertEqual(result["directive"], "request_human_handoff")
        with self.assertRaises(Conflict):
            self.store.set_issue("12045550100", "TEST-1", "Another fault")

    def test_duplicate_unit_is_rejected(self):
        with self.assertRaises(Conflict):
            self.store.create_caller("12045550101", "TEST-1", "Other demo caller")

    def test_caller_address_survives_storage_and_history_lookup(self):
        created = self.store.create_caller(
            "12045550102",
            "TEST-2",
            "Demo Caller",
            streetName="Example Street",
            streetNumber="12",
            municipality="Exampletown",
            zipCode="A1A 1A1",
        )
        reopened = TableStore(self.table)
        history = reopened.caller_history("12045550102")[0]
        for field in ("streetName", "streetNumber", "municipality", "zipCode"):
            self.assertEqual(history[field], created[field])
        self.assertIn(created, reopened.list_callers())

    def test_gateway_greeting_lookup_returns_only_validated_name(self):
        self.assertEqual(
            self.store.lookup_caller_greeting("+12045550100"),
            {"outcome": "matched", "greeting_name": "Demo Caller"},
        )
        duplicate_table = FakeTable()
        duplicate_store = TableStore(duplicate_table)
        duplicate_store.create_caller("12045550100", "TEST-1", "Demo Caller")
        duplicate_table.create_entity(
            {
                "PartitionKey": "surecall",
                "RowKey": "caller_duplicate",
                "callerPhone": "12045550100",
                "unit": "TEST-2",
                "caller": "Another Caller",
            }
        )
        self.assertEqual(
            duplicate_store.lookup_caller_greeting("+12045550100"),
            {"outcome": "ambiguous"},
        )
        self.assertEqual(
            self.store.lookup_caller_greeting("+12045550199"), {"outcome": "not_found"}
        )
        self.assertEqual(
            self.store.lookup_caller_greeting("12045550100"), {"outcome": "invalid"}
        )
        caller = self.table.get_entity("surecall", "caller_12045550100")
        caller["maintenance"] = "update"
        self.table.update_entity(caller, etag=caller.metadata["etag"])
        self.assertEqual(
            self.store.lookup_caller_greeting("+12045550100"), {"outcome": "ambiguous"}
        )

    def test_caller_rekey_updates_orders_and_invalidates_active_issue(self):
        issue, safety = self.ready()
        voice = self.store.create_order(issue, safety)
        self.store.create_operator_order("12045550100", "OP-123", "Door", "OPEN")
        self.store.update_caller(
            "12045550100", "12045550101", "TEST-2", "Updated", streetName="Example"
        )
        self.assertEqual(self.store.caller_history("12045550100"), [])
        self.assertEqual(self.store.caller_history("12045550101")[0]["streetName"], "Example")
        for order_id in (voice["order"]["woId"], "OP-123"):
            order = self.store.get_operator_order(order_id)
            self.assertEqual((order["callerPhone"], order["unit"]), ("12045550101", "TEST-2"))
        with self.assertRaises(Conflict):
            self.store.create_order(issue, safety)
        self.store.update_caller(
            "12045550100", "12045550101", "TEST-2", "Updated", streetName="Example"
        )
        with self.assertRaises(Conflict):
            self.store.create_caller("12045550100", "TEST-1", "Retired phone")

    def test_cascade_resumes_after_partial_batch_and_preserves_tombstones(self):
        for i in range(105):
            self.store.create_operator_order("12045550100", f"OP-{i}", "Demo", "OPEN")
        original = self.table.submit_transaction
        calls = 0

        def fail_after_batch(operations):
            nonlocal calls
            calls += 1
            original(operations)
            if calls == 2:
                raise ServiceResponseError("simulated lost response")

        with patch.object(self.table, "submit_transaction", side_effect=fail_after_batch):
            with self.assertRaises(Unavailable):
                self.store.delete_caller("12045550100")
        with self.assertRaises(Conflict):
            self.store.create_operator_order("12045550100", "OP-new", "Demo", "OPEN")
        with self.assertRaises(Conflict):
            self.store.list_callers()
        self.store.delete_caller("12045550100")
        self.assertEqual(self.store.list_orders(), [])
        self.store.delete_caller("12045550100")
        with self.assertRaises(Conflict):
            self.store.create_caller("12045550100", "TEST-1", "Retired phone")
        self.store.create_caller("12045550101", "TEST-1", "New demo caller")
        with self.assertRaises(Conflict):
            self.store.create_operator_order("12045550101", "OP-0", "Demo", "OPEN")

    def test_rekey_resumes_after_partial_batch(self):
        for i in range(105):
            self.store.create_operator_order("12045550100", f"OP-{i}", "Demo", "OPEN")
        original = self.table.submit_transaction
        calls = 0

        def fail_after_batch(operations):
            nonlocal calls
            calls += 1
            original(operations)
            if calls == 2:
                raise ServiceResponseError("simulated lost response")

        with patch.object(self.table, "submit_transaction", side_effect=fail_after_batch):
            with self.assertRaises(Unavailable):
                self.store.update_caller("12045550100", "12045550101", "TEST-2", "Updated")
        with self.assertRaises(Conflict):
            self.store.caller_history("12045550101")
        with self.assertRaises(Conflict):
            self.store.list_orders()
        self.store.update_caller("12045550100", "12045550101", "TEST-2", "Updated")
        orders = self.store.list_orders()
        self.assertEqual(len(orders), 105)
        self.assertTrue(
            all(o["callerPhone"] == "12045550101" and o["unit"] == "TEST-2" for o in orders)
        )

    def test_deletion_fences_inflight_voice_order(self):
        issue, safety = self.ready()
        started = threading.Event()
        resume = threading.Event()
        original = self.table.submit_transaction

        def delayed(operations):
            if any(op[0] == "create" and op[1]["RowKey"].startswith("order_") for op in operations):
                started.set()
                self.assertTrue(resume.wait(5))
            return original(operations)

        with patch.object(self.table, "submit_transaction", side_effect=delayed):
            with ThreadPoolExecutor() as executor:
                future = executor.submit(self.store.create_order, issue, safety)
                self.assertTrue(started.wait(5))
                self.store.delete_caller("12045550100")
                resume.set()
                with self.assertRaises(Conflict):
                    future.result(5)
        self.assertEqual(self.store.list_orders(), [])

    def test_rekey_fences_inflight_issue_update(self):
        started = threading.Event()
        resume = threading.Event()
        original = self.table.submit_transaction

        def delayed(operations):
            if any(op[1]["RowKey"] == "session" for op in operations):
                started.set()
                self.assertTrue(resume.wait(5))
            return original(operations)

        with patch.object(self.table, "submit_transaction", side_effect=delayed):
            with ThreadPoolExecutor() as executor:
                future = executor.submit(
                    self.store.set_issue, "12045550100", "TEST-1", "Door fault"
                )
                self.assertTrue(started.wait(5))
                self.store.update_caller("12045550100", "12045550101", "TEST-2", "Updated")
                resume.set()
                with self.assertRaises(Conflict):
                    future.result(5)

    def test_operator_order_lifecycle_preserves_voice_idempotency(self):
        order = self.store.create_operator_order(
            "12045550100", "OP-123", "Door fault", "RECEPCIONADO"
        )
        self.assertEqual(
            self.store.create_operator_order("12045550100", "OP-123", "Door fault", "RECEPCIONADO"),
            order,
        )
        with self.assertRaises(Conflict):
            self.store.create_operator_order("12045550100", "OP-123", "Other", "RECEPCIONADO")
        self.store.update_operator_order("OP-123", "Door repaired", "CERRADO")
        self.assertIsNone(self.store.get_order("OP-123"))
        self.assertEqual(self.store.get_operator_order("OP-123")["status"], "CERRADO")
        self.store.delete_operator_order("OP-123")
        self.assertIsNone(self.store.get_operator_order("OP-123"))
        self.assertEqual(self.store.list_orders(), [])
        with self.assertRaises(Conflict):
            self.store.create_operator_order("12045550100", "OP-123", "Door fault", "RECEPCIONADO")

    def test_deleted_voice_order_is_not_recreated_by_retry(self):
        issue, safety = self.ready()
        order = self.store.create_order(issue, safety)
        self.store.delete_operator_order(order["order"]["woId"])
        with self.assertRaises(Conflict):
            self.store.create_order(issue, safety)

    def test_multiple_orders_remain_linked_to_caller(self):
        first_issue, first_safety = self.ready()
        first = self.store.create_order(first_issue, first_safety)
        next_issue = self.store.set_issue("12045550100", "TEST-1", "Second fault")
        next_safety = self.store.record_safety(next_issue["issue_revision"], True)
        second = self.store.create_order(
            next_issue["issue_revision"], next_safety["safety_revision"]
        )
        self.assertEqual(
            set(self.store.caller_history("12045550100")[0]["workOrders"]),
            {first["order"]["woId"], second["order"]["woId"]},
        )

    def test_concurrent_hazard_wins_before_transaction(self):
        issue, safety = self.ready()
        started = threading.Event()
        resume = threading.Event()
        original = self.table.submit_transaction

        def delayed(operations):
            started.set()
            self.assertTrue(resume.wait(5))
            return original(operations)

        with patch.object(self.table, "submit_transaction", side_effect=delayed):
            with ThreadPoolExecutor() as executor:
                future = executor.submit(self.store.create_order, issue, safety)
                self.assertTrue(started.wait(5))
                self.store.report_hazard()
                resume.set()
                with self.assertRaises(Conflict):
                    future.result(5)
        self.assertEqual(self.store.caller_history("12045550100")[0]["workOrders"], [])

    def test_caller_maintenance_wins_before_order_transaction(self):
        issue, safety = self.ready()
        started = threading.Event()
        resume = threading.Event()
        original = self.table.submit_transaction

        def delayed(operations):
            started.set()
            self.assertTrue(resume.wait(5))
            return original(operations)

        with patch.object(self.table, "submit_transaction", side_effect=delayed):
            with ThreadPoolExecutor() as executor:
                future = executor.submit(self.store.create_order, issue, safety)
                self.assertTrue(started.wait(5))
                caller = self.table.get_entity("surecall", "caller_12045550100")
                caller["maintenance"] = "delete"
                self.table.update_entity(caller, etag=caller.metadata["etag"])
                resume.set()
                with self.assertRaises(Conflict):
                    future.result(5)
        with self.assertRaises(Conflict):
            self.store.caller_history("12045550100")

    def test_concurrent_creates_reconcile_to_one_order(self):
        issue, safety = self.ready()
        barrier = threading.Barrier(2)
        original = self.table.submit_transaction

        def concurrent(operations):
            barrier.wait(5)
            return original(operations)

        with patch.object(self.table, "submit_transaction", side_effect=concurrent):
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [
                    executor.submit(self.store.create_order, issue, safety) for _ in range(2)
                ]
                outcomes = []
                for future in futures:
                    try:
                        outcomes.append(future.result(5)["outcome"])
                    except Conflict:
                        outcomes.append("conflict")
        self.assertCountEqual(outcomes, ["confirmed", "conflict"])
        self.assertEqual(self.store.create_order(issue, safety)["outcome"], "confirmed")
        self.assertEqual(len(self.store.caller_history("12045550100")[0]["workOrders"]), 1)

    def test_unknown_response_can_be_reconciled_without_duplicate(self):
        issue, safety = self.ready()
        original = self.table.submit_transaction

        def commit_then_fail(operations):
            original(operations)
            raise ServiceResponseError("simulated lost response")

        with patch.object(self.table, "submit_transaction", side_effect=commit_then_fail):
            with self.assertRaises(Unavailable):
                self.store.create_order(issue, safety)
        result = self.store.create_order(issue, safety)
        self.assertEqual(result["outcome"], "confirmed")
        self.assertEqual(len(self.store.caller_history("12045550100")[0]["workOrders"]), 1)

    def test_missing_table_is_not_reported_as_missing_order(self):
        error = ResourceNotFoundError()
        error.error_code = TableErrorCode.TABLE_NOT_FOUND
        with patch.object(self.table, "get_entity", side_effect=error):
            with self.assertRaises(Unavailable):
                self.store.get_order("TEST-1")

    def test_generic_missing_entity_requires_a_reachable_table(self):
        error = ResourceNotFoundError()
        error.error_code = TableErrorCode.RESOURCE_NOT_FOUND
        with patch.object(self.table, "get_entity", side_effect=error):
            self.assertIsNone(self.store.get_order("TEST-1"))
            with patch.object(
                self.table, "query_entities", side_effect=ServiceResponseError("unavailable")
            ):
                with self.assertRaises(Unavailable):
                    self.store.get_order("TEST-1")

    def test_operator_missing_caller_is_not_reported_as_storage_failure(self):
        error = ResourceNotFoundError()
        error.error_code = TableErrorCode.RESOURCE_NOT_FOUND
        app = create_app(self.store, authorizer=FakeAuthorizer())
        with TestClient(app) as client, patch.object(self.table, "get_entity", side_effect=error):
            response = client.put(
                "/api/callers/12045550101",
                headers={"authorization": "Bearer operator-token"},
                json={"callerPhone": "12045550101", "unit": "TEST-2", "caller": "Demo"},
            )
        self.assertEqual(response.status_code, 404)

    def test_expired_session_fails_closed(self):
        state = self.table.get_entity("surecall", "session")
        state["expires"] = "2000-01-01T00:00:00+00:00"
        self.table.update_entity(state, etag=state.metadata["etag"])
        with self.assertRaises(Conflict):
            self.store.set_issue("12045550100", "TEST-1", "Door fault")

    def test_sdk_serializes_conditional_batch_update(self):
        table = TableClient(
            "https://example.table.core.windows.net",
            table_name="Demo",
            credential=AzureNamedKeyCredential("example", "ZmFrZQ=="),
        )
        session = {"PartitionKey": "demo", "RowKey": "session", "safe": True}
        order = {"PartitionKey": "demo", "RowKey": "order"}
        with patch.object(table, "_batch_send", return_value=[]) as send:
            table.submit_transaction(
                [
                    (
                        "update",
                        session,
                        {
                            "mode": UpdateMode.REPLACE,
                            "etag": 'W/"test"',
                            "match_condition": MatchConditions.IfNotModified,
                        },
                    ),
                    ("create", order),
                ]
            )
        update_request = send.call_args.args[1]
        self.assertEqual(update_request.headers["If-Match"], 'W/"test"')


class HostedHttpTests(unittest.TestCase):
    def test_operator_page_is_public_but_api_still_requires_authorization(self):
        config = {"authMode": "entra", "tenantId": "tenant", "clientId": "client", "scope": "scope"}
        app = create_app(
            TableStore(FakeTable()), authorizer=FakeAuthorizer(), operator_config=config
        )
        with TestClient(app) as client:
            self.assertEqual(client.get("/operator").status_code, 200)
            self.assertEqual(client.get("/operator/config").json(), config)
            self.assertEqual(client.get("/api/callers").status_code, 401)
            self.assertEqual(
                client.get(
                    "/api/callers", headers={"authorization": "Bearer mcp-token"}
                ).status_code,
                403,
            )

    def test_operator_script_is_served_from_web_build_directory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            dist = root / "web" / "dist"
            dist.mkdir(parents=True)
            script = dist / "operator.js"
            script.write_text("test bundle", encoding="utf-8")
            host_file = root / "surecall" / "api" / "app.py"
            with patch("surecall_backend.api.app.__file__", str(host_file)):
                app = create_app(
                    TableStore(FakeTable()),
                    authorizer=FakeAuthorizer(),
                    operator_config={"authMode": "entra"},
                )
                with TestClient(app) as client:
                    response = client.get("/operator/operator.js")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.text, "test bundle")
                    script.unlink()
                    self.assertEqual(client.get("/operator/operator.js").status_code, 503)

    def test_local_operator_page_rejects_forwarded_requests(self):
        app = create_app(
            TableStore(FakeTable()), authorizer=None, operator_config={"authMode": "disabled"}
        )
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            self.assertEqual(client.get("/operator/config").json(), {"authMode": "disabled"})
            self.assertEqual(
                client.get("/operator/config", headers={"x-forwarded-for": "1.2.3.4"}).status_code,
                403,
            )

    def test_operator_caller_update_and_cascade(self):
        store = TableStore(FakeTable())
        store.create_caller("12045550100", "TEST-1", "Demo")
        store.create_operator_order("12045550100", "OP-123", "Demo", "OPEN")
        app = create_app(store, authorizer=FakeAuthorizer())
        operator = {"authorization": "Bearer operator-token"}
        mcp = {"authorization": "Bearer mcp-token"}
        payload = {
            "callerPhone": "12045550101",
            "unit": "TEST-2",
            "caller": "Updated",
            "streetName": "Example",
        }
        with TestClient(app) as client:
            path = "/api/callers/12045550100"
            self.assertEqual(client.put(path, headers=mcp, json=payload).status_code, 403)
            self.assertEqual(client.put(path, headers=operator, json=payload).status_code, 200)
            self.assertEqual(
                client.delete("/api/callers/12045550101", headers=operator).status_code, 204
            )
            self.assertEqual(
                client.get("/api/work-orders/OP-123", headers=operator).status_code, 404
            )

    def test_operator_can_manage_orders_without_voice_session(self):
        store = TableStore(FakeTable())
        store.create_caller("12045550100", "TEST-1", "Demo Caller")
        app = create_app(store, authorizer=FakeAuthorizer())
        operator = {"authorization": "Bearer operator-token"}
        mcp = {"authorization": "Bearer mcp-token"}
        path = "/api/callers/12045550100/work-orders"
        payload = {
            "woId": "OP-123",
            "description": "Demo issue",
            "status": "RECEPCIONADO",
        }
        with TestClient(app) as client:
            self.assertEqual(client.post(path, headers=mcp, json=payload).status_code, 403)
            self.assertEqual(client.post(path, headers=operator, json=payload).status_code, 201)
            updated = client.put(
                "/api/work-orders/OP-123",
                headers=operator,
                json={"description": "Resolved", "status": "CERRADO"},
            )
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(
                client.get("/api/work-orders", headers=operator).json()[0]["status"], "CERRADO"
            )
            self.assertEqual(
                client.delete("/api/work-orders/OP-123", headers=operator).status_code, 204
            )
            self.assertEqual(
                client.get("/api/work-orders/OP-123", headers=operator).status_code, 404
            )

    def test_azurite_mode_uses_loopback_and_does_not_require_cloud_telemetry(self):
        environment = {
            "TABLES_AUTH_MODE": "azurite",
            "AUTH_MODE": "disabled",
            "TABLES_ENDPOINT": "http://127.0.0.1:11002/devstoreaccount1",
            "TABLES_NAME": "SurecallDemo",
        }
        table = TableClient.from_connection_string(
            "UseDevelopmentStorage=true", table_name="SurecallDemo"
        )
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(
                TableServiceClient, "create_table_if_not_exists", autospec=True, return_value=table
            ) as create_table,
        ):
            app = app_from_environment()
        self.assertIsNotNone(app)
        service, name = create_table.call_args.args
        self.assertEqual(service.url, "http://127.0.0.1:11002/devstoreaccount1")
        self.assertEqual(name, "SurecallDemo")

    def test_azurite_table_creation_failure_stops_startup(self):
        environment = {
            "TABLES_AUTH_MODE": "azurite",
            "AUTH_MODE": "disabled",
            "TABLES_ENDPOINT": "http://127.0.0.1:11002/devstoreaccount1",
            "TABLES_NAME": "SurecallDemo",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(
                TableServiceClient,
                "create_table_if_not_exists",
                side_effect=ServiceResponseError("Azurite unavailable"),
            ),
            self.assertRaisesRegex(ServiceResponseError, "Azurite unavailable"),
        ):
            app_from_environment()

    def test_cloud_operator_configuration_uses_public_client_and_api_scope(self):
        tenant = "00000000-0000-0000-0000-000000000001"
        api = "00000000-0000-0000-0000-000000000002"
        browser = "00000000-0000-0000-0000-000000000003"
        environment = {
            "TABLES_ENDPOINT": "https://example.table.core.windows.net",
            "TABLES_NAME": "SurecallDemo",
            "APPLICATIONINSIGHTS_CONNECTION_STRING": "demo",
            "ENTRA_TENANT_ID": tenant,
            "ENTRA_API_CLIENT_ID": api,
            "OPERATOR_SPA_CLIENT_ID": browser,
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("surecall_backend.api.app.azure_tracer", return_value=None),
            patch.object(
                TableServiceClient,
                "create_table_if_not_exists",
                autospec=True,
                return_value=TableClient(
                    endpoint="https://example.table.core.windows.net",
                    table_name="SurecallDemo",
                    credential=AzureNamedKeyCredential("example", "example"),
                ),
            ) as create_table,
        ):
            app = app_from_environment()
        service, name = create_table.call_args.args
        self.assertEqual(service.url, "https://example.table.core.windows.net")
        self.assertEqual(name, "SurecallDemo")
        with TestClient(app) as client:
            self.assertEqual(
                client.get("/operator/config").json(),
                {
                    "authMode": "entra",
                    "tenantId": tenant,
                    "clientId": browser,
                    "scope": f"api://{api}/Operator.Access",
                },
            )

    def test_azurite_mode_rejects_nonlocal_endpoints(self):
        environment = {
            "TABLES_AUTH_MODE": "azurite",
            "TABLES_NAME": "SurecallDemo",
        }
        for endpoint in (
            "http://example.com:11002/devstoreaccount1",
            "https://127.0.0.1:11002/devstoreaccount1",
            "http://127.0.0.1:11002/other",
            "http://127.0.0.1:11002/devstoreaccount1?secret=1",
        ):
            with self.subTest(endpoint=endpoint):
                values = {**environment, "TABLES_ENDPOINT": endpoint}
                with patch.dict(os.environ, values, clear=True):
                    with self.assertRaises(ValueError):
                        app_from_environment()

    def test_connectivity_tool_is_authenticated_and_does_not_access_call_data(self):
        store = Mock(spec=TableStore)
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        app = create_app(
            store,
            authorizer=FakeAuthorizer(),
            tracer=provider.get_tracer("test"),
        )
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "check_connectivity", "arguments": {}},
        }
        with TestClient(app) as client:
            self.assertEqual(client.post("/mcp", json=request).status_code, 401)
            self.assertEqual(
                client.post(
                    "/mcp", headers={"authorization": "Bearer operator-token"}, json=request
                ).status_code,
                403,
            )
            response = client.post(
                "/mcp",
                headers={
                    "authorization": "Bearer mcp-token",
                    "accept": "application/json, text/event-stream",
                },
                json=request,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json()["result"]["structuredContent"],
                {"outcome": "confirmed", "message": "SureCall backend connection is working."},
            )
        self.assertEqual(store.mock_calls, [])
        spans = exporter.get_finished_spans()
        operation = next(span for span in spans if span.name == "check_connectivity")
        request_span = next(span for span in spans if span.name == "mcp_request")
        self.assertEqual(operation.attributes["surecall.outcome"], "confirmed")
        self.assertEqual(operation.parent.span_id, request_span.context.span_id)

    def test_connectivity_rejects_untrusted_correlation_values_in_logs(self):
        app = create_app(Mock(spec=TableStore), authorizer=FakeAuthorizer())
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "check_connectivity", "arguments": {}},
        }
        with TestClient(app) as client:
            for value in ("not-a-uuid", "11111111-1111-1111-1111-111111111111"):
                with self.subTest(value=value):
                    with self.assertLogs("surecall.mcp.server", level="WARNING") as logs:
                        response = client.post(
                            "/mcp",
                            headers={
                                "authorization": "Bearer mcp-token",
                                "accept": "application/json, text/event-stream",
                                "x-surecall-check-id": value,
                            },
                            json=request,
                        )
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("Invalid MCP connectivity correlation ID", logs.output[0])
                    self.assertNotIn(value, str(logs.output))

    def test_mcp_operations_fail_closed_without_trusted_call_context(self):
        table = FakeTable()
        store = TableStore(table)
        app = create_app(store, authorizer=FakeAuthorizer())
        operator = {"authorization": "Bearer operator-token"}
        mcp = {"authorization": "Bearer mcp-token", "accept": "application/json, text/event-stream"}
        with TestClient(app) as client:
            created = client.post(
                "/api/callers",
                headers=operator,
                json={
                    "callerPhone": "12045550100",
                    "unit": "TEST-1",
                    "caller": "Demo Caller",
                    "streetName": "Example Street",
                    "streetNumber": "12",
                },
            )
            self.assertEqual(created.status_code, 201)
            arm = client.post("/api/session/arm", headers=operator, json={})
            self.assertEqual(arm.status_code, 200)
            self.assertEqual(set(arm.json()), {"expires"})

            def invoke(name, arguments):
                response = client.post(
                    "/mcp",
                    headers=mcp,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    },
                )
                self.assertEqual(response.status_code, 200)
                return response.json()["result"]["structuredContent"]

            order = store.create_operator_order("12045550100", "OP-123", "Door fault", "OPEN")
            before = copy.deepcopy(table.rows)
            for name, arguments in (
                ("get_caller_history", {"caller_phone": "12045550100"}),
                ("get_open_work_order", {"wo_id": order["woId"]}),
                ("set_issue", {
                    "caller_phone": "12045550100", "unit": "TEST-1", "summary": "Door fault"
                }),
                ("record_safety", {"issue_revision": 1, "safe": True}),
                ("create_work_order", {"issue_revision": 1, "safety_revision": 1}),
                ("report_hazard", {}),
            ):
                with self.subTest(tool=name):
                    self.assertEqual(
                        invoke(name, arguments),
                        {"outcome": "blocked", "reason": "call_context_unavailable"},
                    )
            self.assertEqual(table.rows, before)
            self.assertEqual(
                client.get(f"/api/work-orders/{order['woId']}", headers=operator).status_code,
                200,
            )

    def test_credentials_are_separate_and_mcp_exposes_no_admin_tools(self):
        store = TableStore(FakeTable())
        operator, mcp = "Bearer operator-token", "Bearer mcp-token"
        app = create_app(store, authorizer=FakeAuthorizer())
        with TestClient(app) as client:
            self.assertEqual(client.post("/api/session/arm", json={}).status_code, 401)
            self.assertEqual(
                client.post(
                    "/api/session/arm", headers={"authorization": mcp}, json={}
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/api/session/arm",
                    headers={"authorization": operator},
                    json={},
                ).status_code,
                200,
            )
            headers = {"authorization": mcp, "accept": "application/json, text/event-stream"}
            self.assertEqual(
                client.post(
                    "/mcp",
                    headers={"authorization": operator, "accept": headers["accept"]},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post("/mcp/", headers={"authorization": operator}, json={}).status_code,
                403,
            )
            response = client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            self.assertEqual(response.status_code, 200)
            tools = {item["name"] for item in response.json()["result"]["tools"]}
            self.assertEqual(
                tools,
                {
                    "check_connectivity",
                    "get_open_work_order",
                    "get_caller_history",
                    "set_issue",
                    "record_safety",
                    "report_hazard",
                    "create_work_order",
                    "lookup_caller_greeting",
                },
            )

    def test_disabled_auth_accepts_only_loopback(self):
        app = create_app(TableStore(FakeTable()), authorizer=None)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            self.assertEqual(client.get("/api/callers").status_code, 200)
            self.assertEqual(
                client.get("/api/callers", headers={"x-forwarded-for": "127.0.0.1"}).status_code,
                403,
            )
        app = create_app(TableStore(FakeTable()), authorizer=None)
        with TestClient(app, client=("192.0.2.1", 50000)) as client:
            self.assertEqual(client.get("/api/callers").status_code, 403)

    def test_disabled_auth_is_rejected_in_container_apps(self):
        environment = {
            "TABLES_AUTH_MODE": "azurite",
            "AUTH_MODE": "disabled",
            "TABLES_ENDPOINT": "http://127.0.0.1:11002/devstoreaccount1",
            "TABLES_NAME": "SurecallDemo",
            "CONTAINER_APP_NAME": "demo",
        }
        with patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(ValueError):
                app_from_environment()

    def test_disabled_auth_is_rejected_for_managed_identity_storage(self):
        environment = {
            "TABLES_AUTH_MODE": "managed_identity",
            "AUTH_MODE": "disabled",
            "TABLES_ENDPOINT": "https://example.table.core.windows.net",
            "TABLES_NAME": "SurecallDemo",
            "APPLICATIONINSIGHTS_CONNECTION_STRING": "test",
        }
        with patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(ValueError):
                app_from_environment()

    def test_application_spans_do_not_include_tool_arguments(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        app = create_app(
            TableStore(FakeTable()),
            authorizer=FakeAuthorizer(),
            tracer=provider.get_tracer("test"),
        )
        with TestClient(app) as client:
            response = client.post(
                "/mcp",
                headers={
                    "authorization": "Bearer mcp-token",
                    "accept": "application/json, text/event-stream",
                    "traceparent": "SENTINEL-TRACE",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_open_work_order", "arguments": {"wo_id": "SENTINEL"}},
                },
            )
            self.assertEqual(response.status_code, 200)
        spans = exporter.get_finished_spans()
        self.assertEqual(len(spans), 2)
        self.assertNotIn("SENTINEL", str([span.attributes for span in spans]))
        operation = next(span for span in spans if span.name == "lookup_order")
        request = next(span for span in spans if span.name == "mcp_request")
        self.assertEqual(operation.attributes["surecall.outcome"], "blocked")
        self.assertTrue(request.attributes["surecall.traceparent.present"])
        self.assertNotIn("surecall.traceparent.fingerprint", request.attributes)
        self.assertFalse(request.attributes["surecall.traceparent.valid"])
        self.assertNotIn("surecall.incoming_trace_id.fingerprint", request.attributes)
        self.assertFalse(request.attributes["surecall.x-ms-client-request-id.present"])

    def test_gateway_caller_lookup_is_identity_scoped_and_minimal(self):
        store = TableStore(FakeTable())
        store.create_caller("12045550100", "TEST-1", "Demo Caller")
        app = create_app(store, authorizer=FakeAuthorizer())
        request = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "lookup_caller_greeting",
                "arguments": {"caller_phone": "+12045550100"},
            },
        }
        with TestClient(app) as client:
            found = client.post(
                "/mcp",
                headers={
                    "authorization": "Bearer gateway-token",
                    "accept": "application/json, text/event-stream",
                },
                json=request,
            )
            self.assertEqual(found.status_code, 200)
            self.assertEqual(
                found.json()["result"]["structuredContent"],
                {"outcome": "matched", "greeting_name": "Demo Caller"},
            )
            with self.assertLogs("surecall.mcp.server", level="WARNING") as logs:
                blocked = client.post(
                    "/mcp",
                    headers={
                        "authorization": "Bearer mcp-token",
                        "accept": "application/json, text/event-stream",
                    },
                    json=request,
                )
            self.assertEqual(
                blocked.json()["result"]["structuredContent"], {"outcome": "blocked"}
            )
            self.assertNotIn("+12045550100", "\n".join(logs.output))
            self.assertNotIn("Demo Caller", "\n".join(logs.output))
            self.assertEqual(
                client.post(
                    "/mcp",
                    headers={"authorization": "Bearer operator-token"},
                    json=request,
                ).status_code,
                403,
            )
            caller_history = {
                **request,
                "id": 4,
                "params": {
                    "name": "get_caller_history",
                    "arguments": {"caller_phone": "+12045550100"},
                },
            }
            still_blocked = client.post(
                "/mcp",
                headers={
                    "authorization": "Bearer gateway-token",
                    "accept": "application/json, text/event-stream",
                },
                json=caller_history,
            )
            self.assertEqual(
                still_blocked.json()["result"]["structuredContent"]["outcome"], "blocked"
            )

    def test_local_gateway_caller_lookup_requires_unforwarded_loopback(self):
        store = TableStore(FakeTable())
        store.create_caller("12045550100", "TEST-1", "Demo Caller")
        app = create_app(store, authorizer=None)
        request = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "lookup_caller_greeting",
                "arguments": {"caller_phone": "+12045550100"},
            },
        }
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            found = client.post(
                "/mcp",
                headers={"accept": "application/json, text/event-stream"},
                json=request,
            )
            self.assertEqual(
                found.json()["result"]["structuredContent"],
                {"outcome": "matched", "greeting_name": "Demo Caller"},
            )
            forwarded = client.post(
                "/mcp",
                headers={
                    "accept": "application/json, text/event-stream",
                    "x-forwarded-for": "192.0.2.1",
                },
                json=request,
            )
            self.assertEqual(forwarded.status_code, 403)

    def test_handoff_diagnostics_do_not_record_trace_or_raw_metadata(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        app = create_app(
            TableStore(FakeTable()),
            authorizer=FakeAuthorizer(),
            tracer=provider.get_tracer("test"),
        )
        trace_id = "1234567890abcdef1234567890abcdef"
        with TestClient(app) as client:
            response = client.post(
                "/mcp",
                headers={
                    "authorization": "Bearer mcp-token",
                    "accept": "application/json, text/event-stream",
                    "traceparent": f"00-{trace_id}-1234567890abcdef-01",
                    "x-ms-foundry-baggage": "SENTINEL-METADATA",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "report_hazard", "arguments": {}},
                },
            )
            self.assertEqual(
                response.json()["result"]["structuredContent"],
                {"outcome": "blocked", "reason": "call_context_unavailable"},
            )
        spans = exporter.get_finished_spans()
        request = next(span for span in spans if span.name == "mcp_request")
        handoff = next(span for span in spans if span.name == "report_hazard")
        self.assertTrue(request.attributes["surecall.traceparent.valid"])
        self.assertTrue(request.attributes["surecall.x-ms-foundry-baggage.present"])
        self.assertEqual(request.attributes["http.response.status_code"], 200)
        self.assertNotIn("surecall.incoming_trace_id.fingerprint", request.attributes)
        self.assertEqual(handoff.attributes["surecall.reason"], "call_context_unavailable")
        self.assertEqual(handoff.attributes["surecall.transfer"], "not_attempted")
        self.assertEqual(handoff.parent.span_id, request.context.span_id)
        self.assertNotIn(trace_id, str([span.attributes for span in spans]))
        self.assertNotIn("SENTINEL-METADATA", str([span.attributes for span in spans]))

    def test_bad_requests_do_not_put_secrets_or_arguments_in_process_logs(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            app = create_app(TableStore(FakeTable()), authorizer=FakeAuthorizer())
            with TestClient(app) as client:
                client.post("/mcp", headers={"authorization": "Bearer SENTINEL-SECRET"}, json={})
                client.post(
                    "/mcp",
                    headers={
                        "authorization": "Bearer mcp-token",
                        "accept": "application/json, text/event-stream",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "record_safety",
                            "arguments": {"issue_revision": "SENTINEL-INPUT", "safe": True},
                        },
                    },
                )
        finally:
            root.removeHandler(handler)
        self.assertNotIn("SENTINEL-SECRET", stream.getvalue())
        self.assertNotIn("SENTINEL-INPUT", stream.getvalue())

    def test_debug_logging_captures_correlatable_metadata_without_payloads_or_secrets(self):
        app = create_app(TableStore(FakeTable()), authorizer=FakeAuthorizer())
        call_id = "12345678-1234-4234-8234-123456789abc"
        conversation_id = "abcdefab-1234-4234-8234-123456789abc"
        trace_id = "1234567890abcdef1234567890abcdef"
        with self.assertLogs("surecall", level="DEBUG") as captured, TestClient(app) as client:
            response = client.post(
                "/mcp",
                headers={
                    "authorization": "Bearer mcp-token",
                    "accept": "application/json, text/event-stream",
                    "cookie": "SENTINEL-COOKIE",
                    "x-ms-call-id": call_id,
                    "x-ms-communication-call-id": "SENTINEL-UNRECOGNIZED",
                    "x-ms-access-token": "SENTINEL-TOKEN",
                    "x-caller-id": "+12045550101",
                    "x-ms-foundry-baggage": "SENTINEL-BAGGAGE",
                    "traceparent": f"00-{trace_id}-1234567890abcdef-01",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "get_open_work_order",
                        "arguments": {"wo_id": "SENTINEL-ARGUMENT"},
                        "_meta": {
                            "context": {"conversationId": conversation_id},
                            "callerPhone": "+12045550102",
                            "authorization": "SENTINEL-META-SECRET",
                            "requestId": "SENTINEL-NON-UUID",
                        },
                    },
                },
            )
        self.assertEqual(response.json()["result"]["structuredContent"]["outcome"], "blocked")
        events = {}
        for record in captured.records:
            if record.name == "surecall.diagnostics":
                name, body = record.getMessage().split(" ", 1)
                events[name] = json.loads(body)
        request = events["mcp_request"]
        tool = events["mcp_tool"]
        self.assertEqual(request["diagnostic_id"], tool["diagnostic_id"])
        self.assertEqual(request["diagnostic_id"], events["mcp_response"]["diagnostic_id"])
        self.assertEqual(request["identifiers"]["x-ms-call-id"], call_id)
        self.assertIn("x-caller-id", request["headers_present"])
        self.assertNotIn("x-caller-id", request["identifiers"])
        self.assertEqual(request["identifiers"]["trace_id"], trace_id)
        self.assertIn("x-ms-foundry-baggage", request["headers_present"])
        self.assertIn("x-ms-communication-call-id", request["headers_present"])
        self.assertIn(
            {"name": "context.conversationId", "type": "str", "value": conversation_id},
            tool["metadata"],
        )
        self.assertIn(
            {"name": "callerPhone", "type": "str"}, tool["metadata"]
        )
        output = " ".join(captured.output)
        for secret in (
            "mcp-token",
            "SENTINEL-COOKIE",
            "SENTINEL-BAGGAGE",
            "SENTINEL-ARGUMENT",
            "SENTINEL-META-SECRET",
            "SENTINEL-NON-UUID",
            "SENTINEL-UNRECOGNIZED",
            "SENTINEL-TOKEN",
            "+12045550101",
            "+12045550102",
        ):
            self.assertNotIn(secret, output)

    def test_info_logging_excludes_debug_metadata(self):
        app = create_app(TableStore(FakeTable()), authorizer=FakeAuthorizer())
        with self.assertLogs("surecall", level="INFO") as captured, TestClient(app) as client:
            client.post(
                "/mcp",
                headers={
                    "authorization": "Bearer mcp-token",
                    "accept": "application/json, text/event-stream",
                    "x-caller-id": "+12045550101",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "report_hazard", "arguments": {}},
                },
            )
        self.assertNotIn("+12045550101", " ".join(captured.output))
        self.assertFalse(any(record.levelno == logging.DEBUG for record in captured.records))

    def test_log_level_configuration_validates_values(self):
        app_logger = logging.getLogger("surecall")
        with (
            patch.object(app_logger, "handlers", [logging.NullHandler()]),
            patch.object(app_logger, "setLevel") as set_level,
            patch.object(logging.getLogger("mcp"), "setLevel") as set_mcp_level,
            patch.object(app_logger, "propagate"),
        ):
            with patch.dict(os.environ, {}, clear=True):
                configure_logging()
            set_level.assert_called_with("INFO")
            with patch.dict(os.environ, {"LOG_LEVEL": "debug"}, clear=True):
                configure_logging()
            set_level.assert_called_with("DEBUG")
            set_mcp_level.assert_called_with(logging.INFO)
            with patch.dict(os.environ, {"LOG_LEVEL": "ERROR"}, clear=True):
                configure_logging()
            set_mcp_level.assert_called_with(logging.ERROR)
            with patch.dict(os.environ, {"LOG_LEVEL": "invalid"}, clear=True):
                with self.assertRaisesRegex(ValueError, "LOG_LEVEL must be"):
                    configure_logging()


if __name__ == "__main__":
    unittest.main()
