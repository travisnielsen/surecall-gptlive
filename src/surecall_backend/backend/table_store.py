from __future__ import annotations

import json
import re
from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import islice
from typing import Any
from uuid import UUID, uuid4

from azure.core import MatchConditions
from azure.core.exceptions import (
    AzureError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.data.tables import TableClient, TableErrorCode, TableTransactionError, UpdateMode

from .address import Address, address_matches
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
_ORDER_ID = re.compile(r"[1-9][0-9]{7}")
_BOUND_REVIEW_FIELDS = (
    "review_sequence",
    "approval_sequence",
    "text_offer_sequence",
    "text_decision_sequence",
    "text_updates",
)
_BOUND_DUPLICATE_FIELDS = ("duplicate_snapshot", "duplicate_generation", "duplicate_result")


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


def _new_order_id(seed: str) -> str:
    """Eight digits, easy to say and hear; derived so that a retried creation reuses it."""
    number = int.from_bytes(sha256(seed.encode("utf-8")).digest()[:8])
    return str(10_000_000 + number % 90_000_000)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _notes(value: str) -> str:
    value = value.strip()
    if len(value) > 512:
        raise ValueError("notes must contain at most 512 characters")
    return value


def _order_history(order: Any) -> dict[str, object]:
    # Orders stored before these fields existed have no dates or notes.
    return {
        "createdAt": order.get("createdAt"),
        "updatedAt": order.get("updatedAt"),
        "notes": order.get("notes", ""),
    }


def _order_record(order: Any) -> dict[str, object]:
    return {
        "woId": order["woId"],
        "status": order["status"],
        "unit": order["unit"],
        "callerPhone": order["callerPhone"],
        "description": order["description"],
        **_order_history(order),
    }


def _unit_key(unit: str) -> str:
    return "unit_" + urlsafe_b64encode(unit.encode("utf-8")).decode("ascii").rstrip("=")


def _conditional_update(entity: Any, replacement: Any | None = None) -> tuple[Any, ...]:
    return (
        "update",
        replacement if replacement is not None else entity,
        {
            "mode": UpdateMode.REPLACE,
            "etag": entity.metadata["etag"],
            "match_condition": MatchConditions.IfNotModified,
        },
    )


def _conditional_delete(entity: Any) -> tuple[Any, ...]:
    return (
        "delete",
        entity,
        {
            "etag": entity.metadata["etag"],
            "match_condition": MatchConditions.IfNotModified,
        },
    )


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

    def _query_limited(self, expression: str, parameters: dict[str, str], limit: int) -> list[Any]:
        try:
            return list(islice(self.table.query_entities(expression, parameters=parameters), limit))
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
        caller["orders_generation"] = uuid4().hex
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

    def create_caller(self, phone: str, unit: str, name: str, **address: str) -> dict[str, object]:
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
            "record_version": uuid4().hex,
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

    def _maintain_caller(self, phone: str, action: str, target: dict[str, str] | None) -> None:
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
                actual = {field: current[field] for field in target if field in current}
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
                operations.append(
                    (
                        "create",
                        {
                            "PartitionKey": PARTITION,
                            "RowKey": f"caller_{target['callerPhone']}",
                            "maintenance": "incoming",
                            "sourcePhone": phone,
                        },
                    )
                )
            if target is not None and target["unit"] != caller["unit"]:
                operations.append(
                    (
                        "create",
                        {
                            "PartitionKey": PARTITION,
                            "RowKey": _unit_key(target["unit"]),
                            "callerPhone": target["callerPhone"],
                        },
                    )
                )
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
                    order
                    for order in orders
                    if order["callerPhone"] != target["callerPhone"]
                    or order["unit"] != target["unit"]
                ]
            if not orders:
                break
            operations = []
            for order in orders[:90]:
                if target is None:
                    replacement = {
                        "PartitionKey": PARTITION,
                        "RowKey": order["RowKey"],
                        "deleted": True,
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
                "PartitionKey": PARTITION,
                "RowKey": caller["RowKey"],
                "deleted": True,
                "completedAction": "delete",
            }
            operations.extend([_conditional_update(caller, retired), _conditional_delete(index)])
        else:
            replacement = {
                "PartitionKey": PARTITION,
                "RowKey": caller["RowKey"],
                "record_version": uuid4().hex,
                **target,
            }
            if target["callerPhone"] != phone:
                incoming = self._get(f"caller_{target['callerPhone']}")
                if (
                    incoming.get("maintenance") != "incoming"
                    or incoming.get("sourcePhone") != phone
                ):
                    raise Conflict("caller reservation changed; reconcile before retry")
                replacement["RowKey"] = incoming["RowKey"]
                retired = {
                    "PartitionKey": PARTITION,
                    "RowKey": caller["RowKey"],
                    "deleted": True,
                    "completedAction": "update",
                    "targetFingerprint": fingerprint,
                }
                operations.extend(
                    [
                        _conditional_update(caller, retired),
                        _conditional_update(incoming, replacement),
                    ]
                )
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
        return [
            {
                "callerPhone": phone,
                "unit": caller["unit"],
                "caller": caller["caller"],
                **{field: caller[field] for field in CALLER_ADDRESS_LIMITS if field in caller},
                "workOrders": [
                    order["woId"]
                    for order in orders
                    if order["status"].upper() not in {"CERRADO", "ANULADO"}
                ],
            }
        ]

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

    @staticmethod
    def _call_context_key(context_id: str) -> str:
        try:
            parsed = UUID(context_id)
        except (TypeError, ValueError, AttributeError) as error:
            raise ValueError("invalid call context ID") from error
        if parsed.version != 4 or str(parsed) != context_id:
            raise ValueError("invalid call context ID")
        return "call_" + sha256(context_id.encode("ascii")).hexdigest()

    @staticmethod
    def _provider_connection_binding(provider_connection_id: str) -> str:
        if (
            not isinstance(provider_connection_id, str)
            or not 1 <= len(provider_connection_id) <= 512
            or any(not 0x21 <= ord(character) <= 0x7E for character in provider_connection_id)
        ):
            raise ValueError("invalid provider connection ID")
        return sha256(
            b"surecall-provider-connection-v1:" + provider_connection_id.encode("ascii")
        ).hexdigest()

    @staticmethod
    def _call_idempotency_key(idempotency_key: str) -> str:
        try:
            parsed = UUID(idempotency_key)
        except (TypeError, ValueError, AttributeError) as error:
            raise ValueError("invalid gateway call idempotency key") from error
        if parsed.version != 4 or str(parsed) != idempotency_key:
            raise ValueError("invalid gateway call idempotency key")
        return "call_key_" + sha256(idempotency_key.encode("ascii")).hexdigest()

    def _active_call_context(self, context_id: str, provider_connection_id: str) -> Any:
        connection_binding = self._provider_connection_binding(provider_connection_id)
        entity = self._get(self._call_context_key(context_id))
        if entity.get("context_id") != context_id:
            raise NotFound("call context not found")
        if entity.get("provider_connection_binding") != connection_binding:
            raise Conflict("provider connection does not match call context")
        if entity.get("state") != "active":
            raise Conflict("call context is not active")
        for field, minimum in (
            ("revision", 1),
            ("issue_revision", 0),
            ("safety_revision", 0),
        ):
            if type(entity.get(field)) is not int or entity[field] < minimum:
                raise Conflict("call context revisions are invalid")
        try:
            expires = datetime.fromisoformat(entity["expires"])
            if expires.tzinfo is None or expires <= datetime.now(UTC):
                raise Conflict("call context is expired")
            phone, unit = entity["caller_phone"], entity["unit"]
            if not isinstance(phone, str) or not isinstance(unit, str):
                raise ValueError("invalid caller binding")
        except (KeyError, TypeError, ValueError) as error:
            raise Conflict("call context is invalid") from error
        matches = self._query_limited(
            "PartitionKey eq @partition and callerPhone eq @phone "
            "and RowKey ge @start and RowKey lt @end",
            {
                "partition": PARTITION,
                "phone": phone,
                "start": "caller_",
                "end": "caller`",
            },
            2,
        )
        if (
            len(matches) != 1
            or matches[0].get("RowKey") != f"caller_{phone}"
            or matches[0].get("deleted")
            or matches[0].get("maintenance")
        ):
            raise Conflict("call context caller is no longer unique")
        caller = self._caller(phone)
        if (
            caller["callerPhone"] != phone
            or caller["unit"] != unit
            or caller.get("record_version") != entity.get("customer_version")
            or not isinstance(caller.get("record_version"), str)
            or not caller["record_version"]
        ):
            raise Conflict("call context caller binding changed")
        return entity

    @staticmethod
    def _call_context_result(entity: Any) -> dict[str, object]:
        return {
            "call_context_id": entity["context_id"],
            "expires": entity["expires"],
            "revision": entity["revision"],
        }

    def open_call_context(
        self, phone: str, idempotency_key: str, provider_connection_id: str
    ) -> dict[str, object]:
        """Open a short-lived call context for one uniquely matched caller.

        The caller row, context, and idempotency record share the store's single
        partition, so their creation is committed in one Table transaction.
        """
        if not isinstance(phone, str) or not _E164.fullmatch(phone):
            raise ValueError("caller phone must be E.164")
        phone = _phone(phone)
        idem_row = self._call_idempotency_key(idempotency_key)
        connection_binding = self._provider_connection_binding(provider_connection_id)

        try:
            prior = self._get(idem_row)
        except NotFound:
            prior = None
        if prior is not None:
            if prior.get("provider_connection_binding") != connection_binding:
                raise Conflict("gateway call idempotency key is already in use")
            existing = self._active_call_context(prior["context_id"], provider_connection_id)
            if existing.get("caller_phone") != phone:
                raise Conflict("gateway call idempotency key is already in use")
            return self._call_context_result(existing)

        matches = self._query_limited(
            "PartitionKey eq @partition and callerPhone eq @phone "
            "and RowKey ge @start and RowKey lt @end",
            {
                "partition": PARTITION,
                "phone": phone,
                "start": "caller_",
                "end": "caller`",
            },
            2,
        )
        if not matches:
            raise NotFound("caller not found")
        if len(matches) != 1:
            raise Conflict("caller match is ambiguous")
        caller = matches[0]
        if (
            caller.get("deleted")
            or caller.get("maintenance")
            or caller.get("callerPhone") != phone
            or caller.get("RowKey") != f"caller_{phone}"
        ):
            raise Conflict("caller match is unavailable")
        unit = caller.get("unit")
        if not isinstance(unit, str) or not unit:
            raise Conflict("caller record is invalid")
        customer_version = caller.get("record_version")
        if customer_version is None:
            customer_version = uuid4().hex
            caller["record_version"] = customer_version
        if not isinstance(customer_version, str) or not customer_version:
            raise Conflict("caller record version is invalid")
        orders_generation = caller.get("orders_generation")
        if orders_generation is None:
            caller["orders_generation"] = uuid4().hex
        elif not isinstance(orders_generation, str) or not orders_generation:
            raise Conflict("caller order generation is invalid")

        context_id = str(uuid4())
        now = datetime.now(UTC)
        context = {
            "PartitionKey": PARTITION,
            "RowKey": self._call_context_key(context_id),
            "context_id": context_id,
            "caller_phone": phone,
            "unit": unit,
            "customer_version": customer_version,
            "provider_connection_binding": connection_binding,
            "state": "active",
            "hazard": False,
            "created": now.isoformat(),
            "expires": (now + timedelta(minutes=15)).isoformat(),
            "revision": 1,
            "issue_revision": 0,
            "safety_revision": 0,
        }
        idempotency = {
            "PartitionKey": PARTITION,
            "RowKey": idem_row,
            "context_id": context_id,
            "provider_connection_binding": connection_binding,
        }
        try:
            self._transaction(
                [
                    _conditional_update(caller),
                    ("create", context),
                    ("create", idempotency),
                ]
            )
        except Conflict as transaction_error:
            # A simultaneous retry may have won the idempotency-key race.
            try:
                prior = self._get(idem_row)
            except NotFound as missing_idempotency_record:
                raise transaction_error from missing_idempotency_record
            if prior.get("provider_connection_binding") != connection_binding:
                raise Conflict(
                    "gateway call idempotency key is already in use"
                ) from transaction_error
            existing = self._active_call_context(prior["context_id"], provider_connection_id)
            if existing.get("caller_phone") != phone:
                raise Conflict(
                    "gateway call idempotency key is already in use"
                ) from transaction_error
            return self._call_context_result(existing)
        return self._call_context_result(context)

    def validate_call_context(
        self, context_id: str, provider_connection_id: str
    ) -> dict[str, object]:
        """Validate a gateway-supplied opaque handle without exposing caller data."""
        entity = self._active_call_context(context_id, provider_connection_id)
        return {
            "revision": entity["revision"],
            "issue_revision": entity["issue_revision"],
            "safety_revision": entity["safety_revision"],
        }

    def _routine_call_context(
        self, context_id: str, provider_connection_id: str, expected_revision: int
    ) -> Any:
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("invalid call context revision")
        context = self._active_call_context(context_id, provider_connection_id)
        if context["revision"] != expected_revision or context.get("hazard") is not False:
            raise Conflict("call context revision changed or hazard is latched")
        return context

    def reference_call_address(
        self, context_id: str, provider_connection_id: str, expected_revision: int
    ) -> dict[str, str]:
        """Read only the address bound to this active gateway call."""
        context = self._routine_call_context(context_id, provider_connection_id, expected_revision)
        caller = self._caller(context["caller_phone"])
        if (
            caller.get("record_version") != context["customer_version"]
            or caller.get("unit") != context["unit"]
        ):
            raise Conflict("call context caller binding changed")
        result: dict[str, str] = {}
        for source, target, limit in (
            ("streetNumber", "streetNumber", 20),
            ("streetName", "streetName", 80),
            ("municipality", "city", 80),
        ):
            value = caller.get(source, "")
            if (
                not isinstance(value, str)
                or len(value) > limit
                or any(ord(character) < 32 or ord(character) == 127 for character in value)
            ):
                raise Conflict("caller address is invalid")
            result[target] = value
        address = Address(result["streetNumber"], result["streetName"], result["city"])
        if not address_matches(address, address):
            raise Conflict("caller address is unavailable")
        if datetime.fromisoformat(context["expires"]) <= datetime.now(UTC):
            raise Conflict("call context is expired")
        self._transaction([_conditional_update(caller), _conditional_update(context)])
        return result

    def verify_call_address(
        self,
        context_id: str,
        provider_connection_id: str,
        expected_revision: int,
        address: Address,
    ) -> dict[str, object]:
        for value, name, limit in (
            (address.street_number, "street number", 20),
            (address.street_name, "street name", 80),
            (address.city, "city", 80),
        ):
            if not isinstance(value, str) or len(value) > limit:
                raise ValueError(f"invalid {name}")

        context = self._routine_call_context(context_id, provider_connection_id, expected_revision)
        caller = self._caller(context["caller_phone"])
        if (
            caller.get("record_version") != context["customer_version"]
            or caller.get("unit") != context["unit"]
        ):
            raise Conflict("call context caller binding changed")
        stored = Address(
            street_number=caller.get("streetNumber", ""),
            street_name=caller.get("streetName", ""),
            city=caller.get("municipality", ""),
        )
        if not all(
            isinstance(value, str)
            for value in (stored.street_number, stored.street_name, stored.city)
        ):
            raise Conflict("caller address is invalid")
        matched = address_matches(stored, address)
        replacement = dict(context)
        replacement["revision"] = expected_revision + 1
        replacement["address_verified"] = matched
        if matched:
            replacement["address_customer_version"] = context["customer_version"]
        else:
            replacement.pop("address_customer_version", None)
        self._transaction(
            [
                _conditional_update(caller),
                _conditional_update(context, replacement),
            ]
        )
        return {
            "outcome": "verified" if matched else "not_verified",
            "revision": replacement["revision"],
        }

    def revoke_call_address(
        self, context_id: str, provider_connection_id: str, expected_revision: int
    ) -> dict[str, object]:
        context = self._routine_call_context(context_id, provider_connection_id, expected_revision)
        caller = self._caller(context["caller_phone"])
        if (
            caller.get("record_version") != context["customer_version"]
            or caller.get("unit") != context["unit"]
        ):
            raise Conflict("call context caller binding changed")
        context["revision"] += 1
        context["address_verified"] = False
        context.pop("address_customer_version", None)
        self._transaction([_conditional_update(caller), _conditional_update(context)])
        return {"outcome": "revoked", "revision": context["revision"]}

    def set_bound_issue(
        self, context_id: str, provider_connection_id: str, expected_revision: int, description: str
    ) -> dict[str, int]:
        if not isinstance(description, str):
            raise ValueError("issue description must be text")
        description = _text(description, "issue description", 512)
        context = self._routine_call_context(context_id, provider_connection_id, expected_revision)
        context["issue_revision"] += 1
        context["safety_revision"] += 1
        context["revision"] += 1
        context["issue_description"] = description
        context["safety"] = "unknown"
        for field in (
            "safety_question_sequence",
            "safety_answer_sequence",
            "created_order_id",
            *_BOUND_DUPLICATE_FIELDS,
            *_BOUND_REVIEW_FIELDS,
        ):
            context.pop(field, None)
        self._replace(context)
        return {
            "revision": context["revision"],
            "issue_revision": context["issue_revision"],
            "safety_revision": context["safety_revision"],
        }

    def record_bound_question(
        self,
        context_id: str,
        provider_connection_id: str,
        expected_revision: int,
        issue_revision: int,
        sequence: int,
    ) -> dict[str, int]:
        if type(sequence) is not int or sequence < 0:
            raise ValueError("invalid question sequence")
        context = self._routine_call_context(context_id, provider_connection_id, expected_revision)
        if (
            type(issue_revision) is not int
            or issue_revision < 1
            or (context["issue_revision"] != issue_revision)
            or context.get("created_order_id") is not None
        ):
            raise Conflict("issue revision changed")
        prior = context.get("safety_question_sequence")
        if prior is not None and (type(prior) is not int or sequence <= prior):
            raise Conflict("safety question sequence is stale")
        for field in ("safety_answer_sequence", *_BOUND_REVIEW_FIELDS[:-1]):
            prior_event = context.get(field)
            if prior_event is not None and (
                type(prior_event) is not int or sequence <= prior_event
            ):
                raise Conflict("safety question precedes a recorded event")
        context["revision"] += 1
        context["safety_revision"] += 1
        context["safety_question_sequence"] = sequence
        context["safety"] = "unknown"
        context.pop("safety_answer_sequence", None)
        for field in _BOUND_REVIEW_FIELDS:
            context.pop(field, None)
        self._replace(context)
        return {"revision": context["revision"], "safety_revision": context["safety_revision"]}

    def record_bound_safety_clearance(
        self,
        context_id: str,
        provider_connection_id: str,
        expected_revision: int,
        issue_revision: int,
        sequence: int,
    ) -> dict[str, int]:
        context = self._routine_call_context(context_id, provider_connection_id, expected_revision)
        question = context.get("safety_question_sequence")
        if (
            type(issue_revision) is not int
            or issue_revision < 1
            or context["issue_revision"] != issue_revision
            or type(question) is not int
            or type(sequence) is not int
            or sequence <= question
            or context.get("safety") != "unknown"
            or context.get("created_order_id") is not None
        ):
            raise Conflict("safety answer is missing, stale or not associated with the question")
        context["revision"] += 1
        context["safety_revision"] += 1
        context["safety"] = "safe"
        context["safety_answer_sequence"] = sequence
        self._replace(context)
        return {"revision": context["revision"], "safety_revision": context["safety_revision"]}

    def latch_call_hazard(self, context_id: str, provider_connection_id: str) -> int:
        for _ in range(5):
            context = self._active_call_context(context_id, provider_connection_id)
            if context.get("hazard") is True:
                return context["revision"]
            if context.get("hazard") is not False:
                raise Conflict("call hazard state is invalid")
            context["hazard"] = True
            context["revision"] += 1
            try:
                self._replace(context)
                return context["revision"]
            except Conflict:
                continue
        raise Conflict("could not latch call hazard; retry and request human attention")

    def _verified_call(self, context: Any) -> Any:
        if context.get("address_verified") is not True or (
            context.get("address_customer_version") != context.get("customer_version")
        ):
            raise Conflict("verified call context is unavailable")
        caller = self._caller(context["caller_phone"])
        if (
            caller.get("record_version") != context["customer_version"]
            or caller.get("unit") != context["unit"]
        ):
            raise Conflict("call context caller binding changed")
        return caller

    def _open_orders_for_context(self, context: Any) -> list[dict[str, object]]:
        orders = self._query(
            "PartitionKey eq @partition and callerPhone eq @phone "
            "and RowKey ge @start and RowKey lt @end",
            {
                "partition": PARTITION,
                "phone": context["caller_phone"],
                "start": "order_",
                "end": "order`",
            },
        )
        result: list[dict[str, object]] = []
        for order in orders:
            if order.get("deleted"):
                continue
            if (
                order.get("callerPhone") != context["caller_phone"]
                or order.get("unit") != context["unit"]
                or not all(
                    isinstance(order.get(field), str) and order[field]
                    for field in ("woId", "description", "status")
                )
            ):
                raise Conflict("caller work-order data is invalid")
            if order["status"].upper() not in {"CERRADO", "ANULADO"}:
                result.append(
                    {
                        "woId": order["woId"],
                        "description": order["description"],
                        "status": order["status"],
                        **_order_history(order),
                    }
                )
        # Newest first: the first order is the call's default.
        result.sort(key=lambda item: str(item["createdAt"] or ""), reverse=True)
        return result

    def verified_open_orders(
        self, context_id: str, provider_connection_id: str, expected_revision: int
    ) -> list[dict[str, object]]:
        context = self._routine_call_context(context_id, provider_connection_id, expected_revision)
        caller = self._verified_call(context)
        result = self._open_orders_for_context(context)
        if datetime.fromisoformat(context["expires"]) <= datetime.now(UTC):
            raise Conflict("call context is expired")
        self._transaction([_conditional_update(caller), _conditional_update(context)])
        return result

    def snapshot_bound_duplicates(
        self,
        context_id: str,
        provider_connection_id: str,
        expected_revision: int,
        issue_revision: int,
    ) -> dict[str, object]:
        context = self._routine_call_context(context_id, provider_connection_id, expected_revision)
        caller = self._verified_call(context)
        if (
            type(issue_revision) is not int
            or issue_revision < 1
            or context["issue_revision"] != issue_revision
            or context.get("safety") != "safe"
            or context.get("created_order_id") is not None
        ):
            raise Conflict("current safe issue is unavailable")
        generation = caller.get("orders_generation")
        if not isinstance(generation, str) or not generation:
            raise Conflict("caller order generation is invalid")
        orders = self._open_orders_for_context(context)
        snapshot = str(uuid4())
        replacement = dict(context)
        replacement["revision"] += 1
        replacement["duplicate_snapshot"] = snapshot
        replacement["duplicate_generation"] = generation
        replacement["duplicate_result"] = "pending"
        for field in _BOUND_REVIEW_FIELDS:
            replacement.pop(field, None)
        if datetime.fromisoformat(context["expires"]) <= datetime.now(UTC):
            raise Conflict("call context is expired")
        self._transaction([_conditional_update(caller), _conditional_update(context, replacement)])
        return {"revision": replacement["revision"], "snapshot": snapshot, "orders": orders}

    def record_bound_duplicate_result(
        self,
        context_id: str,
        provider_connection_id: str,
        expected_revision: int,
        issue_revision: int,
        snapshot: str,
        result: str,
    ) -> dict[str, int]:
        if not isinstance(result, str) or result not in {"clear", "duplicate", "unknown"}:
            raise ValueError("invalid duplicate result")
        context = self._routine_call_context(context_id, provider_connection_id, expected_revision)
        caller = self._verified_call(context)
        if (
            type(issue_revision) is not int
            or issue_revision < 1
            or context["issue_revision"] != issue_revision
            or context.get("safety") != "safe"
            or not isinstance(snapshot, str)
            or context.get("duplicate_snapshot") != snapshot
            or context.get("duplicate_result") != "pending"
            or context.get("duplicate_generation") != caller.get("orders_generation")
            or context.get("created_order_id") is not None
        ):
            raise Conflict("duplicate snapshot is stale or unavailable")
        replacement = dict(context)
        replacement["revision"] += 1
        replacement["duplicate_result"] = result
        self._transaction([_conditional_update(caller), _conditional_update(context, replacement)])
        return {"revision": replacement["revision"]}

    def record_bound_review(
        self,
        context_id: str,
        provider_connection_id: str,
        expected_revision: int,
        issue_revision: int,
        review_sequence: int,
        approval_sequence: int,
    ) -> dict[str, int]:
        context = self._routine_call_context(context_id, provider_connection_id, expected_revision)
        caller = self._verified_call(context)
        answer = context.get("safety_answer_sequence")
        previous_events = tuple(context.get(field) for field in _BOUND_REVIEW_FIELDS[:-1])
        if (
            type(issue_revision) is not int
            or issue_revision < 1
            or context["issue_revision"] != issue_revision
            or context.get("safety") != "safe"
            or context.get("duplicate_result") != "clear"
            or context.get("duplicate_generation") != caller.get("orders_generation")
            or type(answer) is not int
            or type(review_sequence) is not int
            or type(approval_sequence) is not int
            or not answer < review_sequence < approval_sequence
            or any(
                previous is not None and (type(previous) is not int or review_sequence <= previous)
                for previous in previous_events
            )
            or context.get("created_order_id") is not None
        ):
            raise Conflict("current issue review is unavailable or stale")
        context["revision"] += 1
        context["review_sequence"] = review_sequence
        context["approval_sequence"] = approval_sequence
        for field in ("text_offer_sequence", "text_decision_sequence", "text_updates"):
            context.pop(field, None)
        self._transaction([_conditional_update(caller), _conditional_update(context)])
        return {"revision": context["revision"]}

    def record_bound_text_choice(
        self,
        context_id: str,
        provider_connection_id: str,
        expected_revision: int,
        issue_revision: int,
        offer_sequence: int,
        decision_sequence: int,
        accept: bool,
    ) -> dict[str, int]:
        if type(accept) is not bool:
            raise ValueError("invalid text preference")
        context = self._routine_call_context(context_id, provider_connection_id, expected_revision)
        caller = self._verified_call(context)
        approval = context.get("approval_sequence")
        prior_offer = context.get("text_offer_sequence")
        prior_decision = context.get("text_decision_sequence")
        if (
            type(issue_revision) is not int
            or issue_revision < 1
            or context["issue_revision"] != issue_revision
            or context.get("safety") != "safe"
            or context.get("duplicate_result") != "clear"
            or context.get("duplicate_generation") != caller.get("orders_generation")
            or type(approval) is not int
            or type(offer_sequence) is not int
            or type(decision_sequence) is not int
            or not approval < offer_sequence < decision_sequence
            or (
                prior_offer is not None
                and (type(prior_offer) is not int or offer_sequence < prior_offer)
            )
            or (
                prior_decision is not None
                and (
                    type(prior_decision) is not int
                    or decision_sequence <= prior_decision
                    or (offer_sequence != prior_offer and offer_sequence <= prior_decision)
                )
            )
            or context.get("created_order_id") is not None
        ):
            raise Conflict("current text offer is unavailable or stale")
        context["revision"] += 1
        context["text_offer_sequence"] = offer_sequence
        context["text_decision_sequence"] = decision_sequence
        context["text_updates"] = accept
        self._transaction([_conditional_update(caller), _conditional_update(context)])
        return {"revision": context["revision"]}

    def create_bound_order(
        self,
        context_id: str,
        provider_connection_id: str,
        expected_revision: int,
        issue_revision: int,
    ) -> dict[str, object]:
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("invalid call context revision")
        if type(issue_revision) is not int or issue_revision < 1:
            raise ValueError("invalid issue revision")
        context = self._active_call_context(context_id, provider_connection_id)
        caller = self._verified_call(context)
        if context.get("hazard") is not False or context["issue_revision"] != issue_revision:
            raise Conflict("current issue is unavailable")
        order_id = _new_order_id(f"{context_id}-{issue_revision}")
        if context.get("created_order_id") == order_id:
            if (
                expected_revision not in {context["revision"] - 1, context["revision"]}
                or context.get("safety") != "safe"
            ):
                raise Conflict("created order context has changed")
            order = self._get(f"order_{order_id}")
            if (
                order.get("deleted")
                or order.get("callerPhone") != context["caller_phone"]
                or order.get("unit") != context["unit"]
                or order.get("description") != context.get("issue_description")
                or type(order.get("textUpdates")) is not bool
                or not isinstance(order.get("status"), str)
                or not order["status"].strip()
            ):
                raise Conflict("created order cannot be reconciled")
            if datetime.fromisoformat(context["expires"]) <= datetime.now(UTC):
                raise Conflict("call context is expired")
            self._transaction([_conditional_update(caller), _conditional_update(context)])
            return {"outcome": "confirmed", "woId": order_id, "status": order["status"]}
        sequences = tuple(
            context.get(field)
            for field in (
                "safety_question_sequence",
                "safety_answer_sequence",
                "review_sequence",
                "approval_sequence",
                "text_offer_sequence",
                "text_decision_sequence",
            )
        )
        if (
            context["revision"] != expected_revision
            or context.get("created_order_id") is not None
            or context.get("safety") != "safe"
            or context.get("duplicate_result") != "clear"
            or context.get("duplicate_generation") != caller.get("orders_generation")
            or any(type(sequence) is not int for sequence in sequences)
            or sequences[0] < 0
            or not all(left < right for left, right in zip(sequences, sequences[1:], strict=False))
            or type(context.get("text_updates")) is not bool
            or not isinstance(context.get("issue_description"), str)
            or not context["issue_description"].strip()
        ):
            raise Conflict("work-order gates are missing or stale")
        if datetime.fromisoformat(context["expires"]) <= datetime.now(UTC):
            raise Conflict("call context is expired")
        order = {
            "PartitionKey": PARTITION,
            "RowKey": f"order_{order_id}",
            "woId": order_id,
            "callerPhone": context["caller_phone"],
            "unit": context["unit"],
            "description": context["issue_description"],
            "status": "RECEPCIONADO",
            "textUpdates": context["text_updates"],
            "createdAt": (created := _now()),
            "updatedAt": created,
            "notes": "",
        }
        context["created_order_id"] = order_id
        context["revision"] += 1
        self._caller_transaction(caller, [_conditional_update(context), ("create", order)])
        return {"outcome": "confirmed", "woId": order_id, "status": order["status"]}

    def close_call_context(self, context_id: str, provider_connection_id: str) -> dict[str, object]:
        key = self._call_context_key(context_id)
        connection_binding = self._provider_connection_binding(provider_connection_id)
        for _ in range(5):
            entity = self._get(key)
            if entity.get("context_id") != context_id:
                raise NotFound("call context not found")
            if entity.get("provider_connection_binding") != connection_binding:
                raise Conflict("provider connection does not match call context")
            if type(entity.get("revision")) is not int or entity["revision"] < 1:
                raise Conflict("call context revision is invalid")
            created_order_id = entity.get("created_order_id")
            if created_order_id is not None and (
                type(entity.get("issue_revision")) is not int
                or entity["issue_revision"] < 1
                or created_order_id != _new_order_id(f"{context_id}-{entity['issue_revision']}")
            ):
                raise Conflict("call context order receipt is invalid")
            if entity.get("state") == "closed":
                return {
                    "outcome": "closed",
                    "revision": entity["revision"],
                    "createdOrderId": created_order_id,
                }
            if entity.get("state") != "active":
                raise Conflict("call context is invalid")
            entity["state"] = "closed"
            entity["revision"] += 1
            for field in (
                "caller_phone",
                "unit",
                "customer_version",
                "address_customer_version",
                "issue_description",
                "safety_question_sequence",
                "safety_answer_sequence",
                *_BOUND_DUPLICATE_FIELDS,
                *_BOUND_REVIEW_FIELDS,
            ):
                entity.pop(field, None)
            try:
                self._replace(entity)
                return {
                    "outcome": "closed",
                    "revision": entity["revision"],
                    "createdOrderId": created_order_id,
                }
            except Conflict:
                continue
        raise Conflict("could not close call context; retry")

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
            for row in callers
            if not row.get("deleted")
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
        self, phone: str, order_id: str, description: str, status: str, notes: str = ""
    ) -> dict[str, object]:
        phone = _phone(phone)
        order_id = _order_id(order_id)
        if not _ORDER_ID.fullmatch(order_id):
            raise ValueError("operator work-order ID must be 8 digits")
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
            "createdAt": (created := _now()),
            "updatedAt": created,
            "notes": _notes(notes),
        }
        try:
            existing = self._get(order["RowKey"])
        except NotFound:
            self._caller_transaction(caller, [("create", order)])
        else:
            # A retry is the same request; only the timestamps may differ.
            if existing.get("deleted") or any(
                existing.get(field) != order[field]
                for field in ("callerPhone", "unit", "description", "status", "notes")
            ):
                raise Conflict("work-order ID is already in use")
            return _order_record(existing)
        return _order_record(order)

    def update_operator_order(
        self, order_id: str, description: str, status: str, notes: str | None = None
    ) -> dict[str, object]:
        order_id = _order_id(order_id)
        order = self._get(f"order_{order_id}")
        if order.get("deleted"):
            raise NotFound("work order not found")
        caller = self._caller(order["callerPhone"])
        order["description"] = _text(description, "description", 512)
        order["status"] = _text(status, "status", 80)
        if notes is not None:
            order["notes"] = _notes(notes)
        order["updatedAt"] = _now()
        self._caller_transaction(
            caller,
            [
                (
                    "update",
                    order,
                    {
                        "mode": UpdateMode.REPLACE,
                        "etag": order.metadata["etag"],
                        "match_condition": MatchConditions.IfNotModified,
                    },
                )
            ],
        )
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
        self._caller_transaction(
            caller,
            [
                (
                    "update",
                    tombstone,
                    {
                        "mode": UpdateMode.REPLACE,
                        "etag": order.metadata["etag"],
                        "match_condition": MatchConditions.IfNotModified,
                    },
                )
            ],
        )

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
        self._caller_transaction(
            caller,
            [
                (
                    "update",
                    session,
                    {
                        "mode": UpdateMode.REPLACE,
                        "etag": session.metadata["etag"],
                        "match_condition": MatchConditions.IfNotModified,
                    },
                )
            ],
        )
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
        order_id = _new_order_id(f"{session['session_id']}-{issue_revision}")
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
            "createdAt": (created := _now()),
            "updatedAt": created,
            "notes": "",
        }
        session["last_order_id"] = order_id
        self._caller_transaction(
            caller,
            [
                (
                    "update",
                    session,
                    {
                        "mode": UpdateMode.REPLACE,
                        "etag": session.metadata["etag"],
                        "match_condition": MatchConditions.IfNotModified,
                    },
                ),
                ("create", order),
            ],
        )
        return {
            "outcome": "confirmed",
            "order": _order_record(order),
        }
