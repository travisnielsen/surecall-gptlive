import copy
import io
import json
import logging
import os
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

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
from surecall_backend.api.local import load_local_environment
from surecall_backend.api.local import main as start_local_mcp
from surecall_backend.backend.address import Address
from surecall_backend.backend.table_store import (
    Conflict,
    NotFound,
    TableStore,
    Unavailable,
    _new_order_id,
)
from surecall_backend.diagnostics import configure_logging


class LocalMcpCommandTests(unittest.TestCase):
    def test_local_environment_overrides_and_clears_inherited_app_settings(self):
        with TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("AUTH_MODE=disabled\nLOG_LEVEL=DEBUG\n", encoding="utf-8")
            inherited = {
                "AUTH_MODE": "entra",
                "LOG_LEVEL": "INFO",
                "ENTRA_TENANT_ID": "stale",
                "GATEWAY_ENABLE_WORKFLOW": "true",
                "PATH": "/usr/bin",
                "CONTAINER_APP_NAME": "keep-guard",
            }
            with patch.dict(os.environ, inherited, clear=True):
                load_local_environment(env_file)
                self.assertEqual(os.environ["AUTH_MODE"], "disabled")
                self.assertEqual(os.environ["LOG_LEVEL"], "DEBUG")
                self.assertNotIn("ENTRA_TENANT_ID", os.environ)
                self.assertNotIn("GATEWAY_ENABLE_WORKFLOW", os.environ)
                self.assertEqual(os.environ["PATH"], "/usr/bin")
                self.assertEqual(os.environ["CONTAINER_APP_NAME"], "keep-guard")

    def test_local_service_launcher_uses_its_environment_file(self):
        with TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("AUTH_MODE=disabled\n", encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    "scripts/with_local_env.py",
                    str(env_file),
                    sys.executable,
                    "-c",
                    "import os; print(os.environ['AUTH_MODE']); "
                    "print(os.environ.get('GATEWAY_ENABLE_WORKFLOW', 'unset'))",
                ],
                env={**os.environ, "AUTH_MODE": "entra", "GATEWAY_ENABLE_WORKFLOW": "true"},
                capture_output=True,
                text=True,
                check=True,
            )
        self.assertEqual(result.stdout.splitlines(), ["disabled", "unset"])

    def test_requires_environment_file(self):
        with TemporaryDirectory() as directory:
            missing = Path(directory) / ".env"
            with patch("surecall_backend.api.local.Path", return_value=missing) as path:
                with self.assertRaisesRegex(FileNotFoundError, "src/surecall_backend/.env"):
                    start_local_mcp()
                path.assert_called_once_with("src/surecall_backend/.env")

    def test_starts_on_loopback_without_trusting_proxy_headers(self):
        with TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.touch()
            with (
                patch("surecall_backend.api.local.Path", return_value=env_file) as path,
                patch("surecall_backend.api.local.load_local_environment") as load,
                patch("surecall_backend.api.local.uvicorn.run") as run,
            ):
                start_local_mcp()
                path.assert_called_once_with("src/surecall_backend/.env")
                load.assert_called_once_with(env_file)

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
        if header not in {"Bearer operator-token", "Bearer mcp-token", "Bearer gateway-token"}:
            return 401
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
        self.assertEqual(self.store.lookup_caller_greeting("12045550100"), {"outcome": "invalid"})
        caller = self.table.get_entity("surecall", "caller_12045550100")
        caller["maintenance"] = "update"
        self.table.update_entity(caller, etag=caller.metadata["etag"])
        self.assertEqual(
            self.store.lookup_caller_greeting("+12045550100"), {"outcome": "ambiguous"}
        )

    def test_caller_rekey_updates_orders_and_invalidates_active_issue(self):
        issue, safety = self.ready()
        voice = self.store.create_order(issue, safety)
        self.store.create_operator_order("12045550100", "10000123", "Door", "OPEN")
        self.store.update_caller(
            "12045550100", "12045550101", "TEST-2", "Updated", streetName="Example"
        )
        self.assertEqual(self.store.caller_history("12045550100"), [])
        self.assertEqual(self.store.caller_history("12045550101")[0]["streetName"], "Example")
        for order_id in (voice["order"]["woId"], "10000123"):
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
            self.store.create_operator_order("12045550100", str(20000000 + i), "Demo", "OPEN")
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
            self.store.create_operator_order("12045550100", "30000000", "Demo", "OPEN")
        with self.assertRaises(Conflict):
            self.store.list_callers()
        self.store.delete_caller("12045550100")
        self.assertEqual(self.store.list_orders(), [])
        self.store.delete_caller("12045550100")
        with self.assertRaises(Conflict):
            self.store.create_caller("12045550100", "TEST-1", "Retired phone")
        self.store.create_caller("12045550101", "TEST-1", "New demo caller")
        with self.assertRaises(Conflict):
            self.store.create_operator_order("12045550101", "20000000", "Demo", "OPEN")

    def test_rekey_resumes_after_partial_batch(self):
        for i in range(105):
            self.store.create_operator_order("12045550100", str(20000000 + i), "Demo", "OPEN")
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
        with self.assertRaisesRegex(ValueError, "8 digits"):
            self.store.create_operator_order("12045550100", "OP-123", "Door fault", "OPEN")
        order = self.store.create_operator_order(
            "12045550100", "10000123", "Door fault", "RECEPCIONADO", " Parts ordered. "
        )
        self.assertEqual(order["notes"], "Parts ordered.")
        self.assertEqual(order["createdAt"], order["updatedAt"])
        self.assertEqual(
            self.store.create_operator_order(
                "12045550100", "10000123", "Door fault", "RECEPCIONADO", "Parts ordered."
            ),
            order,
        )
        with self.assertRaises(Conflict):
            self.store.create_operator_order("12045550100", "10000123", "Other", "RECEPCIONADO")
        with patch("surecall_backend.backend.table_store._now", return_value="2030-01-01T00:00:00"):
            updated = self.store.update_operator_order("10000123", "Door repaired", "CERRADO")
        self.assertEqual(
            (updated["createdAt"], updated["updatedAt"], updated["notes"]),
            (order["createdAt"], "2030-01-01T00:00:00", "Parts ordered."),
        )
        self.assertIsNone(self.store.get_order("10000123"))
        self.assertEqual(self.store.get_operator_order("10000123")["status"], "CERRADO")
        self.store.delete_operator_order("10000123")
        self.assertIsNone(self.store.get_operator_order("10000123"))
        self.assertEqual(self.store.list_orders(), [])
        with self.assertRaises(Conflict):
            self.store.create_operator_order(
                "12045550100", "10000123", "Door fault", "RECEPCIONADO"
            )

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


class CallContextStoreTests(unittest.TestCase):
    FIRST_CONNECTION = "acs-test-connection-a"
    SECOND_CONNECTION = "acs-test-connection-b"

    def setUp(self):
        self.table = FakeTable()
        self.store = TableStore(self.table)
        self.store.create_caller(
            "12045550100",
            "TEST-1",
            "Demo Caller",
            streetNumber="100",
            streetName="Wacker Drive",
            municipality="Chicago",
        )
        self.store.create_caller("12045550101", "TEST-2", "Second Caller")

    def prepare_safe_issue(self, connection=None):
        connection = connection or self.FIRST_CONNECTION
        opened = self.store.open_call_context("+12045550100", str(uuid4()), connection)
        context_id = opened["call_context_id"]
        verified = self.store.verify_call_address(
            context_id, connection, 1, Address("100", "", "Chicago")
        )
        issue = self.store.set_bound_issue(
            context_id, connection, verified["revision"], "Broken light"
        )
        question = self.store.record_bound_question(
            context_id, connection, issue["revision"], 1, 100
        )
        safe = self.store.record_bound_safety_clearance(
            context_id, connection, question["revision"], 1, 200
        )
        return context_id, safe["revision"]

    def prepare_bound_order(self, connection=None):
        connection = connection or self.FIRST_CONNECTION
        context_id, revision = self.prepare_safe_issue(connection)
        snapshot = self.store.snapshot_bound_duplicates(context_id, connection, revision, 1)
        duplicate = self.store.record_bound_duplicate_result(
            context_id, connection, snapshot["revision"], 1, snapshot["snapshot"], "clear"
        )
        review = self.store.record_bound_review(
            context_id, connection, duplicate["revision"], 1, 300, 400
        )
        choice = self.store.record_bound_text_choice(
            context_id, connection, review["revision"], 1, 500, 600, False
        )
        return context_id, choice["revision"]

    def test_bound_order_requires_current_gates_and_persists_declined_text_choice(self):
        connection = self.FIRST_CONNECTION
        context_id, revision = self.prepare_safe_issue()
        with self.assertRaises(Conflict):
            self.store.create_bound_order(context_id, connection, revision, 1)
        snapshot = self.store.snapshot_bound_duplicates(context_id, connection, revision, 1)
        self.assertEqual(snapshot["orders"], [])
        duplicate = self.store.record_bound_duplicate_result(
            context_id, connection, snapshot["revision"], 1, snapshot["snapshot"], "clear"
        )
        with self.assertRaises(Conflict):
            self.store.record_bound_review(
                context_id, connection, duplicate["revision"], 1, 200, 400
            )
        review = self.store.record_bound_review(
            context_id, connection, duplicate["revision"], 1, 300, 400
        )
        with self.assertRaises(Conflict):
            self.store.create_bound_order(context_id, connection, review["revision"], 1)
        with self.assertRaises(Conflict):
            self.store.record_bound_text_choice(
                context_id, connection, review["revision"], 1, 399, 600, False
            )
        choice = self.store.record_bound_text_choice(
            context_id, connection, review["revision"], 1, 500, 600, False
        )
        created = self.store.create_bound_order(context_id, connection, choice["revision"], 1)
        self.assertEqual(created["outcome"], "confirmed")
        order = self.table.get_entity("surecall", f"order_{created['woId']}")
        self.assertIs(order["textUpdates"], False)
        self.assertEqual(
            self.store.create_bound_order(context_id, connection, choice["revision"], 1), created
        )
        self.store.latch_call_hazard(context_id, connection)
        with self.assertRaises(Conflict):
            self.store.create_bound_order(context_id, connection, choice["revision"], 1)

    def test_duplicate_uncertainty_or_order_change_blocks_create(self):
        context_id, revision = self.prepare_safe_issue()
        connection = self.FIRST_CONNECTION
        snapshot = self.store.snapshot_bound_duplicates(context_id, connection, revision, 1)
        uncertain = self.store.record_bound_duplicate_result(
            context_id, connection, snapshot["revision"], 1, snapshot["snapshot"], "unknown"
        )
        with self.assertRaises(Conflict):
            self.store.record_bound_review(
                context_id, connection, uncertain["revision"], 1, 300, 400
            )
        snapshot = self.store.snapshot_bound_duplicates(
            context_id, connection, uncertain["revision"], 1
        )
        self.store.create_operator_order("12045550100", "30000000", "Other issue", "OPEN")
        with self.assertRaises(Conflict):
            self.store.record_bound_duplicate_result(
                context_id, connection, snapshot["revision"], 1, snapshot["snapshot"], "clear"
            )

    def test_concurrent_new_order_invalidates_prior_duplicate_clearance(self):
        context_id, revision = self.prepare_bound_order()
        self.store.create_operator_order("12045550100", "30000000", "Other issue", "OPEN")
        with self.assertRaises(Conflict):
            self.store.create_bound_order(context_id, self.FIRST_CONNECTION, revision, 1)

    def test_revoked_address_blocks_status_and_order_until_reverified(self):
        context_id, revision = self.prepare_bound_order()
        connection = self.FIRST_CONNECTION
        revoked = self.store.revoke_call_address(context_id, connection, revision)
        with self.assertRaises(Conflict):
            self.store.verified_open_orders(context_id, connection, revoked["revision"])
        with self.assertRaises(Conflict):
            self.store.create_bound_order(context_id, connection, revoked["revision"], 1)
        verified = self.store.verify_call_address(
            context_id, connection, revoked["revision"], Address("100", "", "Chicago")
        )
        self.assertEqual(verified["outcome"], "verified")
        self.assertEqual(
            self.store.create_bound_order(context_id, connection, verified["revision"], 1)[
                "outcome"
            ],
            "confirmed",
        )

    def test_two_calls_cannot_commit_from_same_duplicate_snapshot(self):
        first_id, first_revision = self.prepare_bound_order(self.FIRST_CONNECTION)
        second_id, second_revision = self.prepare_bound_order(self.SECOND_CONNECTION)
        self.store.create_bound_order(first_id, self.FIRST_CONNECTION, first_revision, 1)
        with self.assertRaises(Conflict):
            self.store.create_bound_order(second_id, self.SECOND_CONNECTION, second_revision, 1)

    def test_hazard_racing_create_prevents_persistence(self):
        context_id, revision = self.prepare_bound_order()
        original_transaction = self.store._transaction

        def hazard_before_commit(operations):
            TableStore(self.table).latch_call_hazard(context_id, self.FIRST_CONNECTION)
            original_transaction(operations)

        with patch.object(self.store, "_transaction", side_effect=hazard_before_commit):
            with self.assertRaises(Conflict):
                self.store.create_bound_order(context_id, self.FIRST_CONNECTION, revision, 1)
        self.assertNotIn(
            ("surecall", f"order_{_new_order_id(f'{context_id}-1')}"), self.table.rows
        )

    def test_reasked_safety_question_invalidates_review_and_text_preference(self):
        context_id, revision = self.prepare_bound_order()
        connection = self.FIRST_CONNECTION
        with self.assertRaises(Conflict):
            self.store.record_bound_question(context_id, connection, revision, 1, 200)
        with self.assertRaises(Conflict):
            self.store.record_bound_question(context_id, connection, revision, 1, 550)
        with self.assertRaises(Conflict):
            self.store.record_bound_review(context_id, connection, revision, 1, 550, 650)
        question = self.store.record_bound_question(context_id, connection, revision, 1, 700)
        answer = self.store.record_bound_safety_clearance(
            context_id, connection, question["revision"], 1, 800
        )
        with self.assertRaises(Conflict):
            self.store.create_bound_order(context_id, connection, answer["revision"], 1)
        state = self.table.get_entity("surecall", self.store._call_context_key(context_id))
        self.assertNotIn("approval_sequence", state)
        self.assertNotIn("text_updates", state)

    def test_create_rechecks_event_order_at_the_transaction_boundary(self):
        context_id, revision = self.prepare_bound_order()
        state = self.table.get_entity("surecall", self.store._call_context_key(context_id))
        state["text_decision_sequence"] = 450
        self.table.update_entity(state, etag=state.metadata["etag"])
        with self.assertRaises(Conflict):
            self.store.create_bound_order(context_id, self.FIRST_CONNECTION, revision, 1)

    def test_uncertain_create_reconciles_without_duplicate_creation(self):
        context_id, revision = self.prepare_bound_order()
        submit = self.table.submit_transaction
        attempted = False

        def commit_then_timeout(operations):
            nonlocal attempted
            submit(operations)
            if not attempted and any(op[0] == "create" for op in operations):
                attempted = True
                raise ServiceResponseError("response lost")

        with patch.object(self.table, "submit_transaction", side_effect=commit_then_timeout):
            with self.assertRaises(Unavailable):
                self.store.create_bound_order(context_id, self.FIRST_CONNECTION, revision, 1)
        result = self.store.create_bound_order(context_id, self.FIRST_CONNECTION, revision, 1)
        self.assertEqual(result["outcome"], "confirmed")
        created = [
            key
            for partition, key in self.table.rows
            if partition == "surecall" and key.startswith("order_")
        ]
        self.assertEqual(len(created), 1)

    def test_issue_safety_is_revision_and_question_bound_and_cleared_on_close(self):
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        connection = self.FIRST_CONNECTION
        issue = self.store.set_bound_issue(context_id, connection, 1, "Broken elevator light")
        with self.assertRaises(Conflict):
            self.store.record_bound_safety_clearance(
                context_id, connection, issue["revision"], 1, 200
            )
        question = self.store.record_bound_question(
            context_id, connection, issue["revision"], 1, 100
        )
        for answer in (99, 100):
            with self.assertRaises(Conflict):
                self.store.record_bound_safety_clearance(
                    context_id, connection, question["revision"], 1, answer
                )
        with self.assertRaises(Conflict):
            self.store.record_bound_safety_clearance(
                context_id, connection, question["revision"], 2, 200
            )
        safe = self.store.record_bound_safety_clearance(
            context_id, connection, question["revision"], 1, 200
        )
        with self.assertRaises(Conflict):
            self.store.record_bound_safety_clearance(
                context_id, connection, question["revision"], 1, 201
            )
        corrected = self.store.set_bound_issue(
            context_id, connection, safe["revision"], "Broken door"
        )
        self.assertEqual(corrected["issue_revision"], 2)
        state = self.table.get_entity("surecall", self.store._call_context_key(context_id))
        self.assertEqual(state["safety"], "unknown")
        self.assertNotIn("safety_question_sequence", state)
        self.assertNotIn("safety_answer_sequence", state)
        with self.assertRaises(Conflict):
            self.store.record_bound_safety_clearance(
                context_id, connection, corrected["revision"], 1, 300
            )
        self.store.close_call_context(context_id, connection)
        closed = self.table.get_entity("surecall", self.store._call_context_key(context_id))
        self.assertNotIn("issue_description", closed)

    def test_hazard_and_stale_question_block_bound_safety_updates(self):
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        connection = self.FIRST_CONNECTION
        issue = self.store.set_bound_issue(context_id, connection, 1, "Broken light")
        question = self.store.record_bound_question(
            context_id, connection, issue["revision"], 1, 100
        )
        with self.assertRaises(Conflict):
            self.store.record_bound_question(context_id, connection, question["revision"], 1, 100)
        hazard_revision = self.store.latch_call_hazard(context_id, connection)
        with self.assertRaises(Conflict):
            self.store.record_bound_safety_clearance(
                context_id, connection, hazard_revision, 1, 200
            )
        with self.assertRaises(Conflict):
            self.store.set_bound_issue(context_id, connection, hazard_revision, "New description")

    def test_hazard_racing_safety_clearance_wins_the_conditional_write(self):
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        connection = self.FIRST_CONNECTION
        issue = self.store.set_bound_issue(context_id, connection, 1, "Broken light")
        question = self.store.record_bound_question(
            context_id, connection, issue["revision"], 1, 100
        )
        update = self.table.update_entity

        def hazard_first(entity, **kwargs):
            if entity.get("safety") == "safe":
                self.store.latch_call_hazard(context_id, connection)
            return update(entity, **kwargs)

        with patch.object(self.table, "update_entity", side_effect=hazard_first):
            with self.assertRaises(Conflict):
                self.store.record_bound_safety_clearance(
                    context_id, connection, question["revision"], 1, 200
                )
        state = self.table.get_entity("surecall", self.store._call_context_key(context_id))
        self.assertTrue(state["hazard"])
        self.assertNotEqual(state["safety"], "safe")

    def test_contexts_are_isolated_and_gateway_retries_are_idempotent(self):
        first_key, second_key = str(uuid4()), str(uuid4())
        first = self.store.open_call_context("+12045550100", first_key, self.FIRST_CONNECTION)
        first_retry = self.store.open_call_context("+12045550100", first_key, self.FIRST_CONNECTION)
        second = self.store.open_call_context("+12045550101", second_key, self.SECOND_CONNECTION)

        self.assertEqual(first_retry, first)
        self.assertNotEqual(first["call_context_id"], second["call_context_id"])
        self.assertNotIn("caller_phone", first)
        self.assertEqual(
            self.store.validate_call_context(first["call_context_id"], self.FIRST_CONNECTION),
            {"revision": 1, "issue_revision": 0, "safety_revision": 0},
        )
        self.assertEqual(
            self.store.validate_call_context(second["call_context_id"], self.SECOND_CONNECTION),
            {"revision": 1, "issue_revision": 0, "safety_revision": 0},
        )
        with self.assertRaises(Conflict):
            self.store.validate_call_context(first["call_context_id"], self.SECOND_CONNECTION)
        with self.assertRaises(Conflict):
            self.store.open_call_context("+12045550100", first_key, self.SECOND_CONNECTION)
        with self.assertRaises(Conflict):
            self.store.open_call_context("+12045550101", first_key, self.FIRST_CONNECTION)

        context = self.table.get_entity(
            "surecall", self.store._call_context_key(first["call_context_id"])
        )
        idempotency = self.table.get_entity("surecall", self.store._call_idempotency_key(first_key))
        self.assertNotIn(self.FIRST_CONNECTION, str(context))
        self.assertNotIn(self.FIRST_CONNECTION, str(idempotency))
        self.assertNotIn("caller_phone", idempotency)
        self.assertEqual(len(context["provider_connection_binding"]), 64)

    def test_ambiguous_missing_and_invalid_caller_records_do_not_open_contexts(self):
        with self.assertRaises(ValueError):
            self.store.open_call_context("12045550100", str(uuid4()), self.FIRST_CONNECTION)
        with self.assertRaises(ValueError):
            self.store.open_call_context("+12045550100", str(uuid4()), "bad\nconnection")
        with self.assertRaises(NotFound):
            self.store.open_call_context("+12045550199", str(uuid4()), self.FIRST_CONNECTION)

        self.table.create_entity(
            {
                "PartitionKey": "surecall",
                "RowKey": "caller_duplicate",
                "callerPhone": "12045550100",
                "unit": "TEST-OTHER",
                "caller": "Duplicate",
            }
        )
        with self.assertRaises(Conflict):
            self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)

    def test_expiry_close_and_revision_fencing(self):
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        key = self.store._call_context_key(context_id)
        entity = self.table.get_entity("surecall", key)
        entity["expires"] = "2000-01-01T00:00:00+00:00"
        self.table.update_entity(entity, etag=entity.metadata["etag"])
        with self.assertRaises(Conflict):
            self.store.validate_call_context(context_id, self.FIRST_CONNECTION)
        with self.assertRaises(Conflict):
            self.store.close_call_context(context_id, self.SECOND_CONNECTION)

        closed = self.store.close_call_context(context_id, self.FIRST_CONNECTION)
        self.assertEqual(closed, {"outcome": "closed", "revision": 2, "createdOrderId": None})
        closed_entity = self.table.get_entity("surecall", key)
        self.assertNotIn("caller_phone", closed_entity)
        self.assertNotIn("unit", closed_entity)
        self.assertEqual(self.store.close_call_context(context_id, self.FIRST_CONNECTION), closed)
        with self.assertRaises(Conflict):
            self.store.validate_call_context(context_id, self.FIRST_CONNECTION)

    def test_concurrent_close_retry_recognizes_an_etag_winner(self):
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        original_replace = self.store._replace

        def close_competing_request(stale_entity):
            competing = TableStore(self.table)
            competing.close_call_context(context_id, self.FIRST_CONNECTION)
            original_replace(stale_entity)

        with patch.object(self.store, "_replace", side_effect=close_competing_request):
            result = self.store.close_call_context(context_id, self.FIRST_CONNECTION)
        self.assertEqual(result, {"outcome": "closed", "revision": 2, "createdOrderId": None})
        self.assertEqual(self.store.close_call_context(context_id, self.FIRST_CONNECTION), result)

    def test_close_retries_when_concurrent_address_verification_wins(self):
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        original_replace = self.store._replace
        changed = False

        def verify_before_close(stale_entity):
            nonlocal changed
            if not changed:
                changed = True
                TableStore(self.table).verify_call_address(
                    context_id, self.FIRST_CONNECTION, 1, Address("100", "", "Chicago")
                )
            original_replace(stale_entity)

        with patch.object(self.store, "_replace", side_effect=verify_before_close):
            result = self.store.close_call_context(context_id, self.FIRST_CONNECTION)
        self.assertEqual(result, {"outcome": "closed", "revision": 3, "createdOrderId": None})
        entity = self.table.get_entity("surecall", self.store._call_context_key(context_id))
        self.assertNotIn("caller_phone", entity)

    def test_close_reconciles_committed_order_and_retains_minimal_receipt(self):
        context_id, revision = self.prepare_bound_order()
        created = self.store.create_bound_order(context_id, self.FIRST_CONNECTION, revision, 1)
        closed = self.store.close_call_context(context_id, self.FIRST_CONNECTION)
        self.assertEqual(closed["createdOrderId"], created["woId"])
        self.assertEqual(self.store.close_call_context(context_id, self.FIRST_CONNECTION), closed)
        entity = self.table.get_entity("surecall", self.store._call_context_key(context_id))
        self.assertNotIn("caller_phone", entity)
        self.assertNotIn("unit", entity)
        self.assertNotIn("issue_description", entity)
        with self.assertRaises(Conflict):
            self.store.create_bound_order(context_id, self.FIRST_CONNECTION, revision, 1)

    def test_close_wins_before_dispatched_order_commit(self):
        context_id, revision = self.prepare_bound_order()
        closed = self.store.close_call_context(context_id, self.FIRST_CONNECTION)
        self.assertIsNone(closed["createdOrderId"])
        with self.assertRaises(Conflict):
            self.store.create_bound_order(context_id, self.FIRST_CONNECTION, revision, 1)
        self.assertEqual(self.store.list_orders(), [])

    def test_close_retries_when_order_commit_wins_the_etag_race(self):
        context_id, revision = self.prepare_bound_order()
        original_replace = self.store._replace
        created = None

        def create_before_close(stale_entity):
            nonlocal created
            if created is None:
                created = TableStore(self.table).create_bound_order(
                    context_id, self.FIRST_CONNECTION, revision, 1
                )
            original_replace(stale_entity)

        with patch.object(self.store, "_replace", side_effect=create_before_close):
            closed = self.store.close_call_context(context_id, self.FIRST_CONNECTION)
        self.assertIsNotNone(created)
        self.assertEqual(closed["createdOrderId"], created["woId"])
        self.assertEqual(self.store.close_call_context(context_id, self.FIRST_CONNECTION), closed)

    def test_close_retains_committed_receipt_after_hazard(self):
        context_id, revision = self.prepare_bound_order()
        created = self.store.create_bound_order(context_id, self.FIRST_CONNECTION, revision, 1)
        self.store.latch_call_hazard(context_id, self.FIRST_CONNECTION)
        closed = self.store.close_call_context(context_id, self.FIRST_CONNECTION)
        self.assertEqual(closed["createdOrderId"], created["woId"])
        with self.assertRaises(Conflict):
            self.store.create_bound_order(context_id, self.FIRST_CONNECTION, revision, 1)

    def test_caller_rekey_invalidates_bound_context(self):
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        self.store.update_caller("12045550100", "12045550102", "TEST-3", "Moved Caller")
        with self.assertRaises((Conflict, NotFound)):
            self.store.validate_call_context(opened["call_context_id"], self.FIRST_CONNECTION)

    def test_existing_unversioned_customer_is_bound_atomically(self):
        caller = self.table.get_entity("surecall", "caller_12045550100")
        caller.pop("record_version")
        self.table.update_entity(caller, etag=caller.metadata["etag"])
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        current = self.table.get_entity("surecall", "caller_12045550100")
        context = self.table.get_entity(
            "surecall", self.store._call_context_key(opened["call_context_id"])
        )
        self.assertTrue(current["record_version"])
        self.assertEqual(context["customer_version"], current["record_version"])
        self.store.validate_call_context(opened["call_context_id"], self.FIRST_CONNECTION)

    def test_address_verification_is_revision_bound_and_rejects_conflicting_third_field(self):
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        result = self.store.verify_call_address(
            context_id, self.FIRST_CONNECTION, 1, Address("100", "Wacker Dr", "")
        )
        self.assertEqual(result, {"outcome": "verified", "revision": 2})
        with self.assertRaises(Conflict):
            self.store.verify_call_address(
                context_id, self.FIRST_CONNECTION, 1, Address("100", "", "Chicago")
            )
        with self.assertRaises(Conflict):
            self.store.verify_call_address(
                context_id, self.SECOND_CONNECTION, 2, Address("100", "", "Chicago")
            )
        result = self.store.verify_call_address(
            context_id, self.FIRST_CONNECTION, 2, Address("100", "Wacker Dr", "Boston")
        )
        self.assertEqual(result, {"outcome": "not_verified", "revision": 3})
        context = self.table.get_entity("surecall", self.store._call_context_key(context_id))
        self.assertFalse(context["address_verified"])
        self.assertNotIn("address_customer_version", context)

    def test_customer_change_invalidates_call_even_when_address_is_restored(self):
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        self.store.verify_call_address(
            context_id, self.FIRST_CONNECTION, 1, Address("100", "", "Chicago")
        )
        self.store.update_caller(
            "12045550100",
            "12045550100",
            "TEST-1",
            "Demo Caller",
            streetNumber="100",
            streetName="Wacker Drive",
            municipality="Chicago",
        )
        with self.assertRaises(Conflict):
            self.store.validate_call_context(context_id, self.FIRST_CONNECTION)

    def test_concurrent_customer_change_prevents_address_verification_commit(self):
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        original_transaction = self.store._transaction

        def change_customer_before_commit(operations):
            competing = TableStore(self.table)
            competing.update_caller(
                "12045550100",
                "12045550100",
                "TEST-1",
                "Demo Caller",
                streetNumber="101",
                streetName="Wacker Drive",
                municipality="Chicago",
            )
            original_transaction(operations)

        with patch.object(self.store, "_transaction", side_effect=change_customer_before_commit):
            with self.assertRaises(Conflict):
                self.store.verify_call_address(
                    context_id, self.FIRST_CONNECTION, 1, Address("100", "", "Chicago")
                )
        context = self.table.get_entity("surecall", self.store._call_context_key(context_id))
        self.assertNotIn("address_verified", context)

    def test_two_calls_can_verify_the_same_unchanged_customer(self):
        first = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        second = self.store.open_call_context("+12045550100", str(uuid4()), self.SECOND_CONNECTION)
        for context, connection in (
            (first, self.FIRST_CONNECTION),
            (second, self.SECOND_CONNECTION),
        ):
            result = self.store.verify_call_address(
                context["call_context_id"], connection, 1, Address("100", "", "Chicago")
            )
            self.assertEqual(result["outcome"], "verified")

    def test_status_is_call_bound_address_gated_and_does_not_require_safety_answer(self):
        with patch(
            "surecall_backend.backend.table_store._now",
            return_value="2026-01-01T00:00:00+00:00",
        ):
            self.store.create_operator_order("12045550100", "10000009", "Door", "OPEN")
        self.store.create_operator_order("12045550100", "10000001", "Elevator light", "OPEN")
        self.store.create_operator_order("12045550100", "10000002", "Old issue", "CERRADO")
        self.store.create_operator_order("12045550101", "10000003", "Other customer", "OPEN")
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        with self.assertRaises(Conflict):
            self.store.verified_open_orders(context_id, self.FIRST_CONNECTION, 1)
        self.store.verify_call_address(
            context_id, self.FIRST_CONNECTION, 1, Address("100", "", "Chicago")
        )
        orders = self.store.verified_open_orders(context_id, self.FIRST_CONNECTION, 2)
        # Open orders only, newest first.
        self.assertEqual([order["woId"] for order in orders], ["10000001", "10000009"])
        self.assertEqual(
            set(orders[0]),
            {"woId", "description", "status", "createdAt", "updatedAt", "notes"},
        )
        with self.assertRaises(Conflict):
            self.store.verified_open_orders(context_id, self.SECOND_CONNECTION, 2)
        revision = self.store.latch_call_hazard(context_id, self.FIRST_CONNECTION)
        self.assertEqual(revision, 3)
        self.assertEqual(self.store.latch_call_hazard(context_id, self.FIRST_CONNECTION), 3)
        with self.assertRaises(Conflict):
            self.store.verified_open_orders(context_id, self.FIRST_CONNECTION, 3)
        with self.assertRaises(Conflict):
            self.store.verify_call_address(
                context_id, self.FIRST_CONNECTION, 3, Address("100", "", "Chicago")
            )

    def test_hazard_racing_status_read_prevents_status_result(self):
        self.store.create_operator_order("12045550100", "10000001", "Elevator light", "OPEN")
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        self.store.verify_call_address(
            context_id, self.FIRST_CONNECTION, 1, Address("100", "", "Chicago")
        )
        original_transaction = self.store._transaction

        def latch_before_commit(operations):
            competing = TableStore(self.table)
            competing.latch_call_hazard(context_id, self.FIRST_CONNECTION)
            original_transaction(operations)

        with patch.object(self.store, "_transaction", side_effect=latch_before_commit):
            with self.assertRaises(Conflict):
                self.store.verified_open_orders(context_id, self.FIRST_CONNECTION, 2)

    def test_order_change_racing_status_read_prevents_stale_result(self):
        self.store.create_operator_order("12045550100", "10000001", "Elevator light", "OPEN")
        opened = self.store.open_call_context("+12045550100", str(uuid4()), self.FIRST_CONNECTION)
        context_id = opened["call_context_id"]
        self.store.verify_call_address(
            context_id, self.FIRST_CONNECTION, 1, Address("100", "", "Chicago")
        )
        original_transaction = self.store._transaction

        def change_before_commit(operations):
            TableStore(self.table).update_operator_order("10000001", "Elevator light", "CERRADO")
            original_transaction(operations)

        with patch.object(self.store, "_transaction", side_effect=change_before_commit):
            with self.assertRaises(Conflict):
                self.store.verified_open_orders(context_id, self.FIRST_CONNECTION, 2)

    def test_context_and_idempotency_record_share_atomic_create_boundary(self):
        key = str(uuid4())
        with patch.object(self.table, "submit_transaction", side_effect=ResourceModifiedError()):
            with self.assertRaises(Conflict):
                self.store.open_call_context("+12045550100", key, self.FIRST_CONNECTION)
        self.assertNotIn(("surecall", self.store._call_idempotency_key(key)), self.table.rows)
        self.assertFalse(
            any(
                row_key.startswith("call_")
                for partition, row_key in self.table.rows
                if partition == "surecall"
            )
        )


class CallContextHttpTests(unittest.TestCase):
    PROVIDER_CONNECTION = "acs-test-provider-connection"

    def setUp(self):
        self.table = FakeTable()
        self.store = TableStore(self.table)
        self.store.create_caller(
            "12045550100",
            "TEST-1",
            "Demo Caller",
            streetNumber="100",
            streetName="Wacker Drive",
            municipality="Chicago",
        )

    def test_reference_address_is_private_bound_and_does_not_change_revision(self):
        headers = {"authorization": "Bearer gateway-token"}
        opened = self.store.open_call_context(
            "+12045550100", str(uuid4()), self.PROVIDER_CONNECTION
        )
        body = {
            "callContextId": opened["call_context_id"],
            "providerConnectionId": self.PROVIDER_CONNECTION,
            "revision": 1,
        }
        key = self.store._call_context_key(opened["call_context_id"])
        before = dict(self.table.get_entity("surecall", key))
        path = "/api/call-context/reference-address"
        with TestClient(create_app(self.store, authorizer=FakeAuthorizer())) as client:
            self.assertEqual(client.post(path, json=body).status_code, 401)
            for token in ("operator-token", "mcp-token"):
                self.assertEqual(
                    client.post(
                        path, json=body, headers={"authorization": f"Bearer {token}"}
                    ).status_code,
                    403,
                )
            for fields in (
                {"providerConnectionId": "other-call"},
                {"revision": 2},
            ):
                self.assertEqual(
                    client.post(path, headers=headers, json={**body, **fields}).status_code, 409
                )
            for fields in ({"callerPhone": "+12045550101"}, {"revision": True}):
                self.assertEqual(
                    client.post(path, headers=headers, json={**body, **fields}).status_code, 422
                )
            for _ in range(2):
                result = client.post(path, headers=headers, json=body)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(
                    result.json(),
                    {"streetNumber": "100", "streetName": "Wacker Drive", "city": "Chicago"},
                )
            self.assertEqual(dict(self.table.get_entity("surecall", key)), before)
            self.assertEqual(
                self.store.lookup_caller_greeting("+12045550100"),
                {"outcome": "matched", "greeting_name": "Demo Caller"},
            )
            self.store.create_caller(
                "12045550101", "TEST-2", "Other Caller",
                streetNumber="200", streetName="Other Street", municipality="Other City",
            )
            self.store.update_caller(
                "12045550100", "12045550100", "TEST-1", "Demo Caller",
                streetNumber="100", streetName="Wacker Drive", municipality="Chicago",
            )
            result = client.post(path, headers=headers, json=body)
            self.assertEqual(result.status_code, 409)
            self.assertEqual(result.json(), {"detail": "Operation conflicts with current state"})
            self.store.close_call_context(opened["call_context_id"], self.PROVIDER_CONNECTION)
            self.assertEqual(client.post(path, headers=headers, json=body).status_code, 409)

    def test_reference_address_rejects_malformed_or_insufficient_private_data(self):
        opened = self.store.open_call_context(
            "+12045550100", str(uuid4()), self.PROVIDER_CONNECTION
        )
        body = {
            "callContextId": opened["call_context_id"],
            "providerConnectionId": self.PROVIDER_CONNECTION,
            "revision": 1,
        }
        original = dict(self.table.get_entity("surecall", "caller_12045550100"))
        with TestClient(create_app(self.store, authorizer=FakeAuthorizer())) as client:
            for fields in (
                {"streetNumber": 100},
                {"streetName": None},
                {"municipality": True},
                {"streetNumber": "1" * 21},
                {"streetName": "a" * 81},
                {"municipality": "a" * 81},
                {"streetName": "Private\nStreet"},
                {"municipality": "City\x7f"},
                {"streetName": "unknown", "municipality": "N/A"},
                {"streetNumber": "", "streetName": "   ", "municipality": "..."},
                {"unit": "TEST-OTHER"},
            ):
                with self.subTest(fields=fields):
                    row = self.table.get_entity("surecall", "caller_12045550100")
                    self.table.update_entity({**original, **fields}, etag=row.metadata["etag"])
                    result = client.post(
                        "/api/call-context/reference-address",
                        headers={"authorization": "Bearer gateway-token"}, json=body,
                    )
                    self.assertEqual(result.status_code, 409)
                    self.assertEqual(
                        result.json(), {"detail": "Operation conflicts with current state"}
                    )

    def test_reference_address_conditional_read_rejects_racing_changes(self):
        opened = self.store.open_call_context(
            "+12045550100", str(uuid4()), self.PROVIDER_CONNECTION
        )
        context_id = opened["call_context_id"]
        original_transaction = self.store._transaction

        def latch_before_read(operations):
            TableStore(self.table).latch_call_hazard(context_id, self.PROVIDER_CONNECTION)
            original_transaction(operations)

        with (
            TestClient(create_app(self.store, authorizer=FakeAuthorizer())) as client,
            patch.object(self.store, "_transaction", side_effect=latch_before_read),
        ):
            result = client.post(
                "/api/call-context/reference-address",
                headers={"authorization": "Bearer gateway-token"},
                json={
                    "callContextId": context_id,
                    "providerConnectionId": self.PROVIDER_CONNECTION,
                    "revision": 1,
                },
            )
            self.assertEqual(result.status_code, 409)
        with self.assertRaises(Conflict):
            self.store.reference_call_address(context_id, self.PROVIDER_CONNECTION, 2)

    def test_gateway_intake_endpoints_enforce_ordered_gates_and_binding(self):
        app = create_app(self.store, authorizer=FakeAuthorizer())
        gateway_headers = {"authorization": "Bearer gateway-token"}
        with TestClient(app) as client:
            opened = client.post(
                "/api/call-context/open",
                headers=gateway_headers,
                json={
                    "callerPhone": "+12045550100",
                    "idempotencyKey": str(uuid4()),
                    "providerConnectionId": self.PROVIDER_CONNECTION,
                },
            ).json()
            body = {
                "callContextId": opened["callContextId"],
                "providerConnectionId": self.PROVIDER_CONNECTION,
                "revision": opened["revision"],
            }

            def post(path, **fields):
                response = client.post(
                    "/api/call-context/" + path,
                    headers=gateway_headers,
                    json={**body, **fields},
                )
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()
                if "revision" in result:
                    body["revision"] = result["revision"]
                return result

            issue_body = {**body, "description": "Broken elevator light"}
            self.assertEqual(
                client.post("/api/call-context/issue", json=issue_body).status_code, 401
            )
            self.assertEqual(
                client.post(
                    "/api/call-context/issue",
                    headers={"authorization": "Bearer mcp-token"},
                    json=issue_body,
                ).status_code,
                403,
            )
            issue = post("issue", description="Broken elevator light")
            issue_revision = issue["issue_revision"]
            common = {"issueRevision": issue_revision}
            self.assertEqual(
                client.post(
                    "/api/call-context/safety-clearance",
                    headers=gateway_headers,
                    json={**body, **common, "sequence": 20},
                ).status_code,
                409,
            )
            post("safety-question", **common, sequence=10)
            post("safety-clearance", **common, sequence=20)
            self.assertEqual(
                client.post(
                    "/api/call-context/duplicate-snapshot",
                    headers=gateway_headers,
                    json={**body, **common},
                ).status_code,
                409,
            )
            post("verify-address", streetNumber="100", city="Chicago")
            duplicate = post("duplicate-snapshot", **common)
            self.assertEqual(duplicate["orders"], [])
            post("duplicate-result", **common, snapshot=duplicate["snapshot"], result="clear")
            post("review", **common, reviewSequence=30, approvalSequence=40)
            self.assertEqual(
                client.post(
                    "/api/call-context/text-choice",
                    headers=gateway_headers,
                    json={
                        **body, **common, "offerSequence": 50, "decisionSequence": 60,
                        "accept": "true",
                    },
                ).status_code,
                422,
            )
            post(
                "text-choice", **common, offerSequence=50, decisionSequence=60, accept=False
            )
            create_body = {**body, **common}
            created = post("create-order", **common)
            self.assertEqual(created["outcome"], "confirmed")
            retried = client.post(
                "/api/call-context/create-order", headers=gateway_headers, json=create_body
            )
            self.assertEqual(retried.status_code, 200)
            self.assertEqual(retried.json(), created)
            self.assertEqual(len(self.store.list_orders()), 1)
            self.assertEqual(
                client.post(
                    "/api/call-context/create-order",
                    headers=gateway_headers,
                    json={**create_body, "providerConnectionId": "other-connection"},
                ).status_code,
                409,
            )

    def test_hazard_blocks_intake_endpoints(self):
        app = create_app(self.store, authorizer=FakeAuthorizer())
        headers = {"authorization": "Bearer gateway-token"}
        with TestClient(app) as client:
            opened = client.post(
                "/api/call-context/open",
                headers=headers,
                json={
                    "callerPhone": "+12045550100",
                    "idempotencyKey": str(uuid4()),
                    "providerConnectionId": self.PROVIDER_CONNECTION,
                },
            ).json()
            bound = {
                "callContextId": opened["callContextId"],
                "providerConnectionId": self.PROVIDER_CONNECTION,
            }
            latched = client.post("/api/call-context/latch-hazard", headers=headers, json=bound)
            response = client.post(
                "/api/call-context/issue",
                headers=headers,
                json={**bound, "revision": latched.json()["revision"], "description": "Light"},
            )
            self.assertEqual(response.status_code, 409)

    def test_status_endpoint_requires_gateway_binding_and_verified_address(self):
        self.store.create_operator_order("12045550100", "10000001", "Elevator light", "OPEN")
        app = create_app(self.store, authorizer=FakeAuthorizer())
        gateway_headers = {"authorization": "Bearer gateway-token"}
        with TestClient(app) as client:
            opened = client.post(
                "/api/call-context/open",
                headers=gateway_headers,
                json={
                    "callerPhone": "+12045550100",
                    "idempotencyKey": str(uuid4()),
                    "providerConnectionId": self.PROVIDER_CONNECTION,
                },
            ).json()
            body = {
                "callContextId": opened["callContextId"],
                "providerConnectionId": self.PROVIDER_CONNECTION,
                "revision": 1,
            }
            self.assertEqual(
                client.post(
                    "/api/call-context/open-orders", headers=gateway_headers, json=body
                ).status_code,
                409,
            )
            self.assertEqual(
                client.post(
                    "/api/call-context/open-orders",
                    headers={"authorization": "Bearer mcp-token"},
                    json=body,
                ).status_code,
                403,
            )
            verified = client.post(
                "/api/call-context/verify-address",
                headers=gateway_headers,
                json={**body, "streetNumber": "100", "city": "Chicago"},
            )
            self.assertEqual(verified.status_code, 200)
            body["revision"] = verified.json()["revision"]
            status = client.post(
                "/api/call-context/open-orders", headers=gateway_headers, json=body
            )
            self.assertEqual(status.status_code, 200)
            self.assertEqual([order["woId"] for order in status.json()], ["10000001"])
            revoked = client.post(
                "/api/call-context/revoke-address", headers=gateway_headers, json=body
            )
            self.assertEqual(revoked.json(), {"outcome": "revoked", "revision": 3})
            body["revision"] = 3
            self.assertEqual(
                client.post(
                    "/api/call-context/open-orders", headers=gateway_headers, json=body
                ).status_code,
                409,
            )
            reverified = client.post(
                "/api/call-context/verify-address",
                headers=gateway_headers,
                json={**body, "streetNumber": "100", "city": "Chicago"},
            )
            self.assertEqual(reverified.json()["revision"], 4)
            latch_body = {
                "callContextId": body["callContextId"],
                "providerConnectionId": self.PROVIDER_CONNECTION,
            }
            self.assertEqual(
                client.post(
                    "/api/call-context/latch-hazard",
                    headers={"authorization": "Bearer mcp-token"},
                    json=latch_body,
                ).status_code,
                403,
            )
            latched = client.post(
                "/api/call-context/latch-hazard", headers=gateway_headers, json=latch_body
            )
            self.assertEqual(latched.json(), {"outcome": "latched", "revision": 5})
            body["revision"] = 5
            self.assertEqual(
                client.post(
                    "/api/call-context/open-orders", headers=gateway_headers, json=body
                ).status_code,
                409,
            )
            body["providerConnectionId"] = "other-connection"
            self.assertEqual(
                client.post(
                    "/api/call-context/open-orders", headers=gateway_headers, json=body
                ).status_code,
                409,
            )

    def test_address_endpoint_requires_bound_gateway_context(self):
        app = create_app(self.store, authorizer=FakeAuthorizer())
        gateway_headers = {"authorization": "Bearer gateway-token"}
        with TestClient(app) as client:
            opened = client.post(
                "/api/call-context/open",
                headers=gateway_headers,
                json={
                    "callerPhone": "+12045550100",
                    "idempotencyKey": str(uuid4()),
                    "providerConnectionId": self.PROVIDER_CONNECTION,
                },
            ).json()
            body = {
                "callContextId": opened["callContextId"],
                "providerConnectionId": self.PROVIDER_CONNECTION,
                "revision": 1,
                "streetNumber": "100",
                "city": "Chicago",
            }
            self.assertEqual(
                client.post("/api/call-context/verify-address", json=body).status_code, 401
            )
            self.assertEqual(
                client.post(
                    "/api/call-context/verify-address",
                    headers={"authorization": "Bearer mcp-token"},
                    json=body,
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/api/call-context/verify-address",
                    headers={"authorization": "Bearer operator-token"},
                    json=body,
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/api/call-context/verify-address",
                    headers=gateway_headers,
                    json={**body, "providerConnectionId": "other-call"},
                ).status_code,
                409,
            )
            verified = client.post(
                "/api/call-context/verify-address", headers=gateway_headers, json=body
            )
            self.assertEqual(verified.json(), {"outcome": "verified", "revision": 2})
            protected = client.post(
                "/mcp",
                headers={
                    **gateway_headers,
                    "x-surecall-call-context": opened["callContextId"],
                    "x-surecall-provider-connection-id": self.PROVIDER_CONNECTION,
                    "accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "set_issue",
                        "arguments": {
                            "caller_phone": "12045550100",
                            "unit": "TEST-1",
                            "summary": "Door fault",
                        },
                    },
                },
            )
            self.assertEqual(
                protected.json()["result"]["structuredContent"],
                {"outcome": "blocked", "reason": "address_verification_required"},
            )
            self.assertEqual(
                client.post(
                    "/api/call-context/verify-address", headers=gateway_headers, json=body
                ).status_code,
                409,
            )

    def test_gateway_only_lifecycle_and_protected_mcp_gate(self):
        app = create_app(self.store, authorizer=FakeAuthorizer())
        key = str(uuid4())
        body = {
            "callerPhone": "+12045550100",
            "idempotencyKey": key,
            "providerConnectionId": self.PROVIDER_CONNECTION,
        }
        headers = {"authorization": "Bearer gateway-token"}
        with TestClient(app) as client:
            self.assertEqual(client.post("/api/call-context/open", json=body).status_code, 401)
            self.assertEqual(
                client.post(
                    "/api/call-context/open",
                    headers={"authorization": "Bearer operator-token"},
                    json=body,
                ).status_code,
                403,
            )
            opened = client.post("/api/call-context/open", headers=headers, json=body)
            self.assertEqual(opened.status_code, 200)
            context_id = opened.json()["callContextId"]
            self.assertEqual(
                client.post("/api/call-context/open", headers=headers, json=body).json(),
                opened.json(),
            )
            replayed_on_other_connection = {
                **body,
                "providerConnectionId": "acs-other-call",
            }
            self.assertEqual(
                client.post(
                    "/api/call-context/open",
                    headers=headers,
                    json=replayed_on_other_connection,
                ).status_code,
                409,
            )
            missing_provider_id = {
                "callerPhone": "+12045550100",
                "idempotencyKey": str(uuid4()),
            }
            self.assertEqual(
                client.post(
                    "/api/call-context/open", headers=headers, json=missing_provider_id
                ).status_code,
                422,
            )

            before = copy.deepcopy(self.table.rows)
            result = client.post(
                "/mcp",
                headers={
                    **headers,
                    "x-surecall-call-context": context_id,
                    "x-surecall-provider-connection-id": self.PROVIDER_CONNECTION,
                    "accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "set_issue",
                        "arguments": {
                            "caller_phone": "12045550100",
                            "unit": "TEST-1",
                            "summary": "Door fault",
                        },
                    },
                },
            )
            self.assertEqual(result.status_code, 200)
            self.assertEqual(
                result.json()["result"]["structuredContent"],
                {"outcome": "blocked", "reason": "address_verification_required"},
            )
            mismatched = client.post(
                "/mcp",
                headers={
                    **headers,
                    "x-surecall-call-context": context_id,
                    "x-surecall-provider-connection-id": "acs-other-call",
                    "accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "set_issue",
                        "arguments": {
                            "caller_phone": "12045550100",
                            "unit": "TEST-1",
                            "summary": "Cross-call attempt",
                        },
                    },
                },
            )
            self.assertEqual(
                mismatched.json()["result"]["structuredContent"],
                {"outcome": "blocked", "reason": "call_context_unavailable"},
            )
            self.assertEqual(self.table.rows, before)

            wrong_close = client.post(
                "/api/call-context/close",
                headers=headers,
                json={"callContextId": context_id, "providerConnectionId": "acs-other-call"},
            )
            self.assertEqual(wrong_close.status_code, 409)
            closed = client.post(
                "/api/call-context/close",
                headers=headers,
                json={
                    "callContextId": context_id,
                    "providerConnectionId": self.PROVIDER_CONNECTION,
                },
            )
            self.assertEqual(closed.status_code, 200)
            self.assertEqual(closed.json()["revision"], 2)

    def test_unauthenticated_call_context_is_restricted_to_loopback(self):
        app = create_app(self.store, authorizer=None)
        payload = {
            "callerPhone": "+12045550100",
            "idempotencyKey": str(uuid4()),
            "providerConnectionId": self.PROVIDER_CONNECTION,
        }
        with TestClient(
            app, base_url="http://127.0.0.1:8002", client=("127.0.0.1", 50000)
        ) as client:
            response = client.post(
                "/api/call-context/open", json=payload
            )
            self.assertEqual(response.status_code, 200)
            for headers in (
                {"x-forwarded-for": "127.0.0.1"},
                {"origin": "http://example.com"},
                {"host": "example.com"},
            ):
                response = client.post("/api/call-context/open", json=payload, headers=headers)
                self.assertEqual(response.status_code, 403)
        app = create_app(self.store, authorizer=None)
        with TestClient(
            app, base_url="http://127.0.0.1:8002", client=("192.0.2.1", 50000)
        ) as client:
            self.assertEqual(client.post("/api/call-context/open", json=payload).status_code, 403)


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
        store.create_operator_order("12045550100", "10000123", "Demo", "OPEN")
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
                client.get("/api/work-orders/10000123", headers=operator).status_code, 404
            )

    def test_operator_can_manage_orders_without_voice_session(self):
        store = TableStore(FakeTable())
        store.create_caller("12045550100", "TEST-1", "Demo Caller")
        app = create_app(store, authorizer=FakeAuthorizer())
        operator = {"authorization": "Bearer operator-token"}
        mcp = {"authorization": "Bearer mcp-token"}
        path = "/api/callers/12045550100/work-orders"
        payload = {
            "woId": "10000123",
            "notes": "Technician assigned.",
            "description": "Demo issue",
            "status": "RECEPCIONADO",
        }
        with TestClient(app) as client:
            self.assertEqual(client.post(path, headers=mcp, json=payload).status_code, 403)
            self.assertEqual(client.post(path, headers=operator, json=payload).status_code, 201)
            updated = client.put(
                "/api/work-orders/10000123",
                headers=operator,
                json={"description": "Resolved", "status": "CERRADO"},
            )
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(updated.json()["notes"], "Technician assigned.")
            self.assertEqual(
                client.get("/api/work-orders", headers=operator).json()[0]["status"], "CERRADO"
            )
            self.assertEqual(
                client.delete("/api/work-orders/10000123", headers=operator).status_code, 204
            )
            self.assertEqual(
                client.get("/api/work-orders/10000123", headers=operator).status_code, 404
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

            order = store.create_operator_order("12045550100", "10000123", "Door fault", "OPEN")
            before = copy.deepcopy(table.rows)
            for name, arguments in (
                ("get_caller_history", {"caller_phone": "12045550100"}),
                ("get_open_work_order", {"wo_id": order["woId"]}),
                (
                    "set_issue",
                    {"caller_phone": "12045550100", "unit": "TEST-1", "summary": "Door fault"},
                ),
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
            self.assertEqual(blocked.json()["result"]["structuredContent"], {"outcome": "blocked"})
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
        self.assertIn({"name": "callerPhone", "type": "str"}, tool["metadata"])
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
