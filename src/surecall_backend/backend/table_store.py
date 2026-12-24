from __future__ import annotations

import json
import re
from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import islice
from typing import Any
from uuid import uuid4

from azure.core import MatchConditions
from azure.core.exceptions import (
    AzureError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.data.tables import TableClient, TableErrorCode, TableTransactionError, UpdateMode

from .lookup import normalize_caller_phone

PARTITION = "surecall"
SESSION = "session"
CALLER_ADDRESS_LIMITS = {
    "streetName": 80,
    "streetNumber": 20,
    "addressHelp": 120,
    "zipCode": 20,
    "provinceCode": 20,
    "province": 80,
    "municipalityCode": 20,
    "municipality": 80,
}
_E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")


class DemoError(Exception):
    pass


class Conflict(DemoError):
    pass


class NotFound(DemoError):
    pass


class Unavailable(DemoError):
    pass


def _phone(value: str) -> str:
    phone = normalize_caller_phone(value)
    if not 7 <= len(phone) <= 15:
        raise ValueError("phone must contain 7 to 15 digits")
    return phone


def _text(value: str, name: str, limit: int) -> str:
    value = value.strip()
    if not value or len(value) > limit:
        raise ValueError(f"{name} must contain 1 to {limit} characters")
    return value


def _order_id(value: str) -> str:
    value = _text(value, "work-order ID", 100)
    if any(c in value for c in "/\\#?"):
        raise ValueError("invalid work-order ID")
    return value


def _order_record(order: Any) -> dict[str, object]:
    return {
        "woId": order["woId"],
        "status": order["status"],
        "unit": order["unit"],
        "callerPhone": order["callerPhone"],
        "description": order["description"],
    }


def _unit_key(unit: str) -> str:
    return "unit_" + urlsafe_b64encode(unit.encode("utf-8")).decode("ascii").rstrip("=")


def _conditional_update(entity: Any, replacement: Any | None = None) -> tuple[Any, ...]:
    return ("update", replacement if replacement is not None else entity, {
        "mode": UpdateMode.REPLACE,
        "etag": entity.metadata["etag"],
        "match_condition": MatchConditions.IfNotModified,
    })


def _conditional_delete(entity: Any) -> tuple[Any, ...]:
    return ("delete", entity, {
        "etag": entity.metadata["etag"],
        "match_condition": MatchConditions.IfNotModified,
    })


class TableStore:
    """Single-partition store; the service credential is not a call identity."""

    def __init__(self, table: TableClient) -> None:
        self.table = table

    def _entity_missing(self, error: ResourceNotFoundError) -> bool:
        code = getattr(error, "error_code", None)
        if code == TableErrorCode.ENTITY_NOT_FOUND:
            return True
        if code == TableErrorCode.RESOURCE_NOT_FOUND:
            self.check_ready()
            return True
        return False

    def _get(self, key: str) -> Any:
        try:
            return self.table.get_entity(PARTITION, key)
        except ResourceNotFoundError as error:
            if self._entity_missing(error):
                raise NotFound("record not found") from error
            raise Unavailable("storage unavailable") from error
        except AzureError as error:
            raise Unavailable("storage unavailable") from error

    def _query(self, expression: str, parameters: dict[str, str]) -> list[Any]:
        try:
            return list(self.table.query_entities(expression, parameters=parameters))
        except AzureError as error:
            raise Unavailable("storage unavailable") from error

    def _query_limited(
        self, expression: str, parameters: dict[str, str], limit: int
    ) -> list[Any]:
        try:
            return list(islice(
                self.table.query_entities(expression, parameters=parameters), limit
            ))
        except AzureError as error:
            raise Unavailable("storage unavailable") from error

    def _replace(self, entity: Any) -> None:
        try:
            self.table.update_entity(
                entity,
                mode=UpdateMode.REPLACE,
                etag=entity.metadata["etag"],
                match_condition=MatchConditions.IfNotModified,
            )
        except ResourceModifiedError as error:
            raise Conflict("state changed; retry the operation") from error
        except AzureError as error:
            raise Unavailable("storage unavailable") from error

    def _caller(self, phone: str) -> Any:
        caller = self._get(f"caller_{phone}")
        if caller.get("deleted"):
            raise NotFound("caller not found")
        if caller.get("maintenance"):
            raise Conflict("caller maintenance is in progress")
        return caller

    def _transaction(self, operations: list[Any]) -> None:
        try:
            self.table.submit_transaction(operations)
        except (ResourceModifiedError, ResourceExistsError) as error:
            raise Conflict("state changed; reconcile before retry") from error
        except TableTransactionError as error:
            if error.status_code in {404, 409, 412}:
                raise Conflict("state changed; reconcile before retry") from error
            raise Unavailable("storage outcome unknown; reconcile before retry") from error
        except AzureError as error:
            raise Unavailable("storage outcome unknown; reconcile before retry") from error

    def _caller_transaction(self, caller: Any, operations: list[Any]) -> None:
        self._transaction([_conditional_update(caller), *operations])

    def _active(self) -> Any:
        try:
            session = self._get(SESSION)
        except NotFound as error:
            raise Conflict("demo session is not armed") from error
        try:
            expires = datetime.fromisoformat(session["expires"])
            if expires.tzinfo is None or expires <= datetime.now(UTC):
                raise Conflict("demo session is expired")
        except (KeyError, TypeError, ValueError) as error:
            raise Conflict("demo session is invalid") from error
        return session

    def require_routine(self) -> None:
        if self._active()["hazard"]:
            raise Conflict("hazard is latched; request human attention")

    def check_ready(self) -> None:
        self._query(
            "PartitionKey eq @partition and RowKey ge @start and RowKey lt @end",
            {"partition": PARTITION, "start": SESSION, "end": f"{SESSION}~"},
        )

    def arm(self, minutes: int) -> dict[str, object]:
        if not 1 <= minutes <= 60:
            raise ValueError("session duration must be between 1 and 60 minutes")
        entity = {
            "PartitionKey": PARTITION,
            "RowKey": SESSION,
            "session_id": uuid4().hex,
            "expires": (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat(),
            "hazard": False,
            "issue_revision": 0,
            "safety_revision": 0,
            "safety": "unknown",
        }
        try:
            existing = self.table.get_entity(PARTITION, SESSION)
        except ResourceNotFoundError as error:
            if not self._entity_missing(error):
                raise Unavailable("storage unavailable") from error
            try:
                self.table.create_entity(entity)
            except ResourceExistsError as error:
                raise Conflict("session changed; retry arming") from error
            except AzureError as error:
                raise Unavailable("storage unavailable") from error
        except AzureError as error:
            raise Unavailable("storage unavailable") from error
        else:
            try:
                self.table.update_entity(
                    entity,
                    mode=UpdateMode.REPLACE,
                    etag=existing.metadata["etag"],
                    match_condition=MatchConditions.IfNotModified,
                )
            except ResourceModifiedError as error:
                raise Conflict("session changed; retry arming") from error
            except AzureError as error:
                raise Unavailable("storage unavailable") from error
        return {"expires": entity["expires"]}

    def create_caller(
        self, phone: str, unit: str, name: str, **address: str
    ) -> dict[str, object]:
        phone = _phone(phone)
        unit = _text(unit, "unit", 80)
        name = _text(name, "name", 80)
        if address.keys() - CALLER_ADDRESS_LIMITS.keys():
            raise ValueError("unrecognized caller address field")
        address = {
            field: _text(value, field, CALLER_ADDRESS_LIMITS[field])
            for field, value in address.items()
        }
        entity = {
            "PartitionKey": PARTITION,
            "RowKey": f"caller_{phone}",
            "callerPhone": phone,
            "unit": unit,
            "caller": name,
            **address,
        }
        index = {
            "PartitionKey": PARTITION,
            "RowKey": _unit_key(unit),
            "callerPhone": phone,
        }
        try:
            self.table.submit_transaction([("create", entity), ("create", index)])
        except ResourceExistsError as error:
            raise Conflict("caller or unit already exists") from error
        except TableTransactionError as error:
            if error.status_code == 409:
                raise Conflict("caller or unit already exists") from error
            raise Unavailable("storage unavailable or creation outcome unknown") from error
        except AzureError as error:
            raise Unavailable("storage unavailable") from error
        return {"callerPhone": phone, "unit": unit, "caller": name, **address}

    def update_caller(
        self, old_phone: str, phone: str, unit: str, name: str, **address: str
    ) -> dict[str, str]:
        old_phone, phone = _phone(old_phone), _phone(phone)
        unit, name = _text(unit, "unit", 80), _text(name, "name", 80)
        if address.keys() - CALLER_ADDRESS_LIMITS.keys():
            raise ValueError("unrecognized caller address field")
        address = {
            field: _text(value, field, CALLER_ADDRESS_LIMITS[field])
            for field, value in address.items()
        }
        target = {"callerPhone": phone, "unit": unit, "caller": name, **address}
        self._maintain_caller(old_phone, "update", target)
        return target

    def delete_caller(self, phone: str) -> None:
        self._maintain_caller(_phone(phone), "delete", None)

    def _maintain_caller(
        self, phone: str, action: str, target: dict[str, str] | None
    ) -> None:
        caller = self._get(f"caller_{phone}")
        encoded_target = json.dumps(target, sort_keys=True, separators=(",", ":"))
        fingerprint = sha256(encoded_target.encode("utf-8")).hexdigest()
        if caller.get("deleted"):
            if action == "delete" and caller.get("completedAction") == "delete":
                return
            if (
                action == "update"
                and caller.get("completedAction") == "update"
                and caller.get("targetFingerprint") == fingerprint
                and target is not None
            ):
                current = self._caller(target["callerPhone"])
                actual = {
                    field: current[field] for field in target
                    if field in current
                }
                if actual == target and all(
                    field not in current for field in CALLER_ADDRESS_LIMITS if field not in target
                ):
                    return
            raise Conflict("caller identifier was retired; reconcile before retry")
        if caller.get("maintenance"):
            if caller["maintenance"] != action or caller.get("target") != encoded_target:
                raise Conflict("a different caller maintenance operation is in progress")
        else:
            caller["maintenance"], caller["target"] = action, encoded_target
            operations: list[Any] = []
            if target is not None and target["callerPhone"] != phone:
                operations.append(("create", {
                    "PartitionKey": PARTITION,
                    "RowKey": f"caller_{target['callerPhone']}",
                    "maintenance": "incoming",
                    "sourcePhone": phone,
                }))
            if target is not None and target["unit"] != caller["unit"]:
                operations.append(("create", {
                    "PartitionKey": PARTITION,
                    "RowKey": _unit_key(target["unit"]),
                    "callerPhone": target["callerPhone"],
                }))
            try:
                session = self._get(SESSION)
            except NotFound:
                pass
            else:
                if session.get("phone") == phone:
                    session["issue_revision"] += 1
                    session["safety_revision"] += 1
                    session["safety"] = "unknown"
                    for field in ("phone", "unit", "summary", "last_order_id"):
                        session.pop(field, None)
                    operations.append(_conditional_update(session))
            self._caller_transaction(caller, operations)

        while True:
            caller = self._get(f"caller_{phone}")
            if caller.get("maintenance") != action or caller.get("target") != encoded_target:
                raise Conflict("caller maintenance changed; reconcile before retry")
            orders = self._query(
                "PartitionKey eq @partition and callerPhone eq @phone "
                "and RowKey ge @start and RowKey lt @end",
                {"partition": PARTITION, "phone": phone, "start": "order_", "end": "order`"},
            )
            if target is not None:
                orders = [
                    order for order in orders
                    if order["callerPhone"] != target["callerPhone"]
                    or order["unit"] != target["unit"]
                ]
            if not orders:
                break
            operations = []
            for order in orders[:90]:
                if target is None:
                    replacement = {
                        "PartitionKey": PARTITION, "RowKey": order["RowKey"], "deleted": True
                    }
                else:
                    replacement = dict(order)
                    replacement["callerPhone"] = target["callerPhone"]
                    replacement["unit"] = target["unit"]
                operations.append(_conditional_update(order, replacement))
            self._caller_transaction(caller, operations)

        index = self._get(_unit_key(caller["unit"]))
        operations = []
        if target is None:
            retired = {
                "PartitionKey": PARTITION, "RowKey": caller["RowKey"],
                "deleted": True, "completedAction": "delete",
            }
            operations.extend([_conditional_update(caller, retired), _conditional_delete(index)])
        else:
            replacement = {"PartitionKey": PARTITION, "RowKey": caller["RowKey"], **target}
            if target["callerPhone"] != phone:
                incoming = self._get(f"caller_{target['callerPhone']}")
                if (
                    incoming.get("maintenance") != "incoming"
                    or incoming.get("sourcePhone") != phone
                ):
                    raise Conflict("caller reservation changed; reconcile before retry")
                replacement["RowKey"] = incoming["RowKey"]
                retired = {
                    "PartitionKey": PARTITION, "RowKey": caller["RowKey"], "deleted": True,
                    "completedAction": "update", "targetFingerprint": fingerprint,
                }
                operations.extend([
                    _conditional_update(caller, retired), _conditional_update(incoming, replacement)
                ])
            else:
                operations.append(_conditional_update(caller, replacement))
            if target["unit"] != caller["unit"]:
                operations.append(_conditional_delete(index))
            elif target["callerPhone"] != phone:
                index["callerPhone"] = target["callerPhone"]
                operations.append(_conditional_update(index))
        self._transaction(operations)

    def caller_history(self, phone: str) -> list[dict[str, object]]:
        phone = _phone(phone)
        try:
            caller = self._caller(phone)
        except NotFound:
            return []
        orders = self._query(
            "PartitionKey eq @partition and callerPhone eq @phone "
            "and RowKey ge @start and RowKey lt @end",
            {"partition": PARTITION, "phone": phone, "start": "order_", "end": "order`"},
        )
        try:
            current = self._caller(phone)
        except NotFound as error:
            raise Conflict("caller changed; retry lookup") from error
        if current.metadata["etag"] != caller.metadata["etag"]:
            raise Conflict("caller changed; retry lookup")
        return [{
            "callerPhone": phone,
            "unit": caller["unit"],
            "caller": caller["caller"],
            **{field: caller[field] for field in CALLER_ADDRESS_LIMITS if field in caller},
            "workOrders": [
                order["woId"]
                for order in orders
                if order["status"].upper() not in {"CERRADO", "ANULADO"}
            ],
        }]

    def lookup_caller_greeting(self, phone: str) -> dict[str, str]:
        if not isinstance(phone, str) or not _E164.fullmatch(phone):
            return {"outcome": "invalid"}
        normalized = _phone(phone)
        try:
            callers = self._query_limited(
                "PartitionKey eq @partition and callerPhone eq @phone "
                "and RowKey ge @start and RowKey lt @end",
                {
                    "partition": PARTITION,
                    "phone": normalized,
                    "start": "caller_",
                    "end": "caller`",
                },
                2,
            )
        except Unavailable:
            return {"outcome": "unavailable"}
        if not callers:
            return {"outcome": "not_found"}
        if len(callers) > 1:
            return {"outcome": "ambiguous"}
        caller = callers[0]
        if caller.get("deleted"):
            return {"outcome": "not_found"}
        if caller.get("maintenance"):
            return {"outcome": "ambiguous"}
        if caller.get("callerPhone") != normalized:
            return {"outcome": "unavailable"}
        name = caller.get("caller")
        if not isinstance(name, str):
            return {"outcome": "unavailable"}
        try:
            name = _text(name, "name", 80)
        except ValueError:
            return {"outcome": "unavailable"}
        if any(ord(character) < 32 or ord(character) == 127 for character in name):
            return {"outcome": "unavailable"}
        return {"outcome": "matched", "greeting_name": name}

    def list_callers(self) -> list[dict[str, object]]:
        callers = self._query(
            "PartitionKey eq @partition and RowKey ge @start and RowKey lt @end",
            {"partition": PARTITION, "start": "caller_", "end": "caller`"},
        )
        if any(row.get("maintenance") for row in callers):
            raise Conflict("caller maintenance is in progress")
        return [
            {
                "callerPhone": row["callerPhone"],
                "unit": row["unit"],
                "caller": row["caller"],
                **{field: row[field] for field in CALLER_ADDRESS_LIMITS if field in row},
            }
            for row in callers if not row.get("deleted")
        ]

    def get_order(self, order_id: str) -> dict[str, object] | None:
        order = self.get_operator_order(order_id)
        if order is None or str(order["status"]).upper() in {"CERRADO", "ANULADO"}:
            return None
        return order

    def get_operator_order(self, order_id: str) -> dict[str, object] | None:
        order_id = _order_id(order_id)
        try:
            order = self._get(f"order_{order_id}")
        except NotFound:
            return None
        if order.get("deleted"):
            return None
        try:
            caller = self._caller(order["callerPhone"])
        except NotFound as error:
            raise Conflict("caller changed; retry lookup") from error
        if caller["unit"] != order["unit"]:
            raise Conflict("caller changed; retry lookup")
        return _order_record(order)

    def list_orders(self) -> list[dict[str, object]]:
        orders = self._query(
            "PartitionKey eq @partition and RowKey ge @start and RowKey lt @end",
            {"partition": PARTITION, "start": "order_", "end": "order`"},
        )
        results = []
        for order in orders:
            if not order.get("deleted"):
                try:
                    caller = self._caller(order["callerPhone"])
                except NotFound as error:
                    raise Conflict("caller changed; retry lookup") from error
                if caller["unit"] != order["unit"]:
                    raise Conflict("caller changed; retry lookup")
                results.append(_order_record(order))
        return results

    def create_operator_order(
        self, phone: str, order_id: str, description: str, status: str
    ) -> dict[str, object]:
        phone = _phone(phone)
        order_id = _order_id(order_id)
        if not order_id.startswith("OP-"):
            raise ValueError("operator work-order ID must start with OP-")
        description = _text(description, "description", 512)
        status = _text(status, "status", 80)
        caller = self._caller(phone)
        order = {
            "PartitionKey": PARTITION,
            "RowKey": f"order_{order_id}",
            "woId": order_id,
            "callerPhone": phone,
            "unit": caller["unit"],
            "description": description,
            "status": status,
        }
        try:
            existing = self._get(order["RowKey"])
        except NotFound:
            self._caller_transaction(caller, [("create", order)])
        else:
            if existing.get("deleted") or _order_record(existing) != _order_record(order):
                raise Conflict("work-order ID is already in use")
            return _order_record(existing)
        return _order_record(order)

    def update_operator_order(
        self, order_id: str, description: str, status: str
    ) -> dict[str, object]:
        order_id = _order_id(order_id)
        order = self._get(f"order_{order_id}")
        if order.get("deleted"):
            raise NotFound("work order not found")
        caller = self._caller(order["callerPhone"])
        order["description"] = _text(description, "description", 512)
        order["status"] = _text(status, "status", 80)
        self._caller_transaction(caller, [("update", order, {
            "mode": UpdateMode.REPLACE,
            "etag": order.metadata["etag"],
            "match_condition": MatchConditions.IfNotModified,
        })])
        return _order_record(order)

    def delete_operator_order(self, order_id: str) -> None:
        order_id = _order_id(order_id)
        order = self._get(f"order_{order_id}")
        if order.get("deleted"):
            raise NotFound("work order not found")
        caller = self._caller(order["callerPhone"])
        tombstone = {
            "PartitionKey": PARTITION,
            "RowKey": order["RowKey"],
            "deleted": True,
        }
        self._caller_transaction(caller, [("update", tombstone, {
            "mode": UpdateMode.REPLACE,
            "etag": order.metadata["etag"],
            "match_condition": MatchConditions.IfNotModified,
        })])

    def set_issue(self, phone: str, unit: str, summary: str) -> dict[str, object]:
        phone, unit = _phone(phone), _text(unit, "unit", 80)
        summary = _text(summary, "summary", 512)
        caller = self._caller(phone)
        if caller["unit"] != unit:
            raise NotFound("caller and unit do not match")
        session = self._active()
        if session["hazard"]:
            raise Conflict("hazard is latched")
        if (
            session.get("phone") == phone
            and session.get("unit") == unit
            and session.get("summary") == summary
            and session["issue_revision"] > 0
        ):
            return {"issue_revision": session["issue_revision"]}
        session["issue_revision"] += 1
        session["safety_revision"] += 1
        session["safety"] = "unknown"
        session["phone"], session["unit"], session["summary"] = phone, unit, summary
        self._caller_transaction(caller, [("update", session, {
            "mode": UpdateMode.REPLACE,
            "etag": session.metadata["etag"],
            "match_condition": MatchConditions.IfNotModified,
        })])
        return {"issue_revision": session["issue_revision"]}

    def record_safety(self, issue_revision: int, safe: bool) -> dict[str, object]:
        session = self._active()
        if session["hazard"] or session["issue_revision"] != issue_revision:
            raise Conflict("hazard or stale issue")
        session["safety_revision"] += 1
        session["safety"] = "safe" if safe else "hazard"
        if not safe:
            session["hazard"] = True
        self._replace(session)
        return {
            "safety_revision": session["safety_revision"],
            "directive": "continue" if safe else "request_human_handoff",
        }

    def report_hazard(self) -> dict[str, object]:
        for _ in range(5):
            session = self._active()
            if session["hazard"]:
                break
            session["hazard"] = True
            try:
                self._replace(session)
                break
            except Conflict:
                continue
        else:
            raise Conflict("could not latch hazard; retry and request human attention")
        return {"directive": "request_human_handoff"}

    def create_order(self, issue_revision: int, safety_revision: int) -> dict[str, object]:
        session = self._active()
        if (
            session["hazard"]
            or session["issue_revision"] != issue_revision
            or session["safety_revision"] != safety_revision
            or session["safety"] != "safe"
            or issue_revision < 1
        ):
            raise Conflict("safety check missing, stale, or hazard latched")
        caller = self._caller(session["phone"])
        if caller["unit"] != session["unit"]:
            raise Conflict("caller or unit changed; record the issue again")
        order_id = f"DEMO-{session['session_id']}-{issue_revision}"
        try:
            existing = self._get(f"order_{order_id}")
        except NotFound:
            pass
        else:
            if existing.get("deleted"):
                raise Conflict("work order was deleted; do not recreate it")
            return {"outcome": "confirmed", "order": _order_record(existing)}
        order = {
            "PartitionKey": PARTITION,
            "RowKey": f"order_{order_id}",
            "woId": order_id,
            "callerPhone": session["phone"],
            "unit": session["unit"],
            "description": session["summary"],
            "status": "RECEPCIONADO",
        }
        session["last_order_id"] = order_id
        self._caller_transaction(caller, [
            ("update", session, {
                "mode": UpdateMode.REPLACE,
                "etag": session.metadata["etag"],
                "match_condition": MatchConditions.IfNotModified,
            }),
            ("create", order),
        ])
        return {
            "outcome": "confirmed",
            "order": _order_record(order),
        }
