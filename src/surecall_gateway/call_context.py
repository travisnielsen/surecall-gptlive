from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal, TypeVar
from uuid import UUID, uuid4

import httpx
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from .calls import Call, is_valid_caller_phone
from .mcp_client import McpConnectivityClient
from .telemetry import GatewayTelemetry

_T = TypeVar("_T")
logger = logging.getLogger("surecall.gateway")
_ORDER_ID = re.compile(r"[1-9][0-9]{7}")


@dataclass(frozen=True, slots=True)
class CallContext:
    context_id: str = field(repr=False)
    expires: datetime
    revision: int


@dataclass(frozen=True, slots=True)
class CustomerAddress:
    street_number: str = field(repr=False)
    street_name: str = field(repr=False)
    city: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class OpenOrder:
    order_id: str = field(repr=False)
    description: str = field(repr=False)
    status: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    notes: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class DuplicateSnapshot:
    snapshot_id: str = field(repr=False)
    orders: tuple[OpenOrder, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class CreatedOrder:
    order_id: str = field(repr=False)
    status: str


class CallContextBackend:
    """Call-context operations; never accepts model-supplied identity."""

    def __init__(
        self, mcp: McpConnectivityClient, *, telemetry: GatewayTelemetry | None = None
    ) -> None:
        if mcp.auth_mode == "entra" and (mcp.credential is None or mcp.scope is None):
            raise ValueError("call contexts require authenticated backend access")
        self._mcp = mcp
        self._base_url = mcp.endpoint.removesuffix("/mcp")
        self._telemetry = telemetry if telemetry is not None else GatewayTelemetry()

    async def _post(self, path: str, payload: dict[str, object]) -> object:
        credential, scope = self._mcp.credential, self._mcp.scope
        with self._telemetry.span("gateway.call_context.request"):
            async with asyncio.timeout(10):
                headers: dict[str, str] = {}
                if self._mcp.auth_mode == "entra":
                    if credential is None or scope is None:
                        raise RuntimeError("authenticated backend credential is unavailable")
                    token = await credential.get_token(scope)
                    headers["Authorization"] = f"Bearer {token.token}"
                if self._telemetry.enabled:
                    TraceContextTextMapPropagator().inject(headers)
                async with httpx.AsyncClient(
                    headers=headers,
                    transport=self._mcp.transport,
                    timeout=httpx.Timeout(8),
                    follow_redirects=False,
                    trust_env=self._mcp.auth_mode != "disabled",
                ) as client:
                    response = await client.post(f"{self._base_url}{path}", json=payload)
                    response.raise_for_status()
                    return response.json()

    async def open(
        self, caller_phone: str, provider_connection_id: str, idempotency_key: str
    ) -> CallContext:
        if not is_valid_caller_phone(caller_phone):
            raise ValueError("invalid trusted caller phone")
        _connection(provider_connection_id)
        _uuid4(idempotency_key)
        result = await self._post(
            "/api/call-context/open",
            {
                "callerPhone": caller_phone,
                "providerConnectionId": provider_connection_id,
                "idempotencyKey": idempotency_key,
            },
        )
        if not isinstance(result, dict) or set(result) != {"callContextId", "expires", "revision"}:
            raise ValueError("invalid call-context open response")
        context_id = result["callContextId"]
        _uuid4(context_id)
        expires_raw, revision = result["expires"], result["revision"]
        if not isinstance(expires_raw, str) or type(revision) is not int or revision < 1:
            raise ValueError("invalid call-context open response")
        try:
            expires = datetime.fromisoformat(expires_raw)
        except ValueError:
            raise ValueError("invalid call-context expiration") from None
        if expires.tzinfo is None or expires <= datetime.now(UTC):
            raise ValueError("call context is expired")
        return CallContext(context_id, expires, revision)

    async def reference_address(
        self, context: CallContext, provider_connection_id: str
    ) -> CustomerAddress:
        _connection(provider_connection_id)
        _uuid4(context.context_id)
        result = await self._post(
            "/api/call-context/reference-address",
            {
                "callContextId": context.context_id,
                "providerConnectionId": provider_connection_id,
                "revision": context.revision,
            },
        )
        if not isinstance(result, dict) or set(result) != {"streetNumber", "streetName", "city"}:
            raise ValueError("invalid reference-address response")
        values: list[str] = []
        for key, limit in (("streetNumber", 20), ("streetName", 80), ("city", 80)):
            value = result[key]
            if (
                not isinstance(value, str)
                or len(value) > limit
                or any(ord(character) < 32 or ord(character) == 127 for character in value)
            ):
                raise ValueError("invalid reference-address response")
            values.append(value)
        components = values.copy()
        leading = re.match(r"^\s*(\d[\w/-]*)\s+(\S.*)$", components[1])
        if leading and not _meaningful_address_component(components[0]):
            components[0], components[1] = leading.groups()
        if sum(_meaningful_address_component(value) for value in components) < 2:
            raise ValueError("invalid reference-address response")
        return CustomerAddress(*values)

    async def verify_address(
        self,
        context: CallContext,
        provider_connection_id: str,
        *,
        street_number: str = "",
        street_name: str = "",
        city: str = "",
    ) -> tuple[bool, CallContext]:
        _connection(provider_connection_id)
        _uuid4(context.context_id)
        result = await self._post(
            "/api/call-context/verify-address",
            {
                "callContextId": context.context_id,
                "providerConnectionId": provider_connection_id,
                "revision": context.revision,
                "streetNumber": street_number,
                "streetName": street_name,
                "city": city,
            },
        )
        if (
            not isinstance(result, dict)
            or set(result) != {"outcome", "revision"}
            or not isinstance(result["outcome"], str)
            or result["outcome"] not in {"verified", "not_verified"}
            or type(result["revision"]) is not int
            or result["revision"] != context.revision + 1
        ):
            raise ValueError("invalid address verification response")
        return (
            result["outcome"] == "verified",
            CallContext(context.context_id, context.expires, result["revision"]),
        )

    async def close(self, context_id: str, provider_connection_id: str) -> str | None:
        _uuid4(context_id)
        _connection(provider_connection_id)
        result = await self._post(
            "/api/call-context/close",
            {
                "callContextId": context_id,
                "providerConnectionId": provider_connection_id,
            },
        )
        if (
            not isinstance(result, dict)
            or set(result) != {"outcome", "revision", "createdOrderId"}
            or result["outcome"] != "closed"
            or type(result["revision"]) is not int
            or result["revision"] < 2
            or (
                result["createdOrderId"] is not None
                and (
                    not isinstance(result["createdOrderId"], str)
                    or not result["createdOrderId"].strip()
                    or len(result["createdOrderId"]) > 100
                )
            )
        ):
            raise ValueError("invalid call-context close response")
        order_id = result["createdOrderId"]
        if order_id is not None and not _ORDER_ID.fullmatch(order_id):
            raise ValueError("invalid call-context close receipt")
        return order_id

    async def revoke_address(
        self, context: CallContext, provider_connection_id: str
    ) -> CallContext:
        _connection(provider_connection_id)
        _uuid4(context.context_id)
        result = await self._post(
            "/api/call-context/revoke-address",
            {
                "callContextId": context.context_id,
                "providerConnectionId": provider_connection_id,
                "revision": context.revision,
            },
        )
        if (
            not isinstance(result, dict)
            or set(result) != {"outcome", "revision"}
            or result["outcome"] != "revoked"
            or type(result["revision"]) is not int
            or result["revision"] != context.revision + 1
        ):
            raise ValueError("invalid address revocation response")
        return CallContext(context.context_id, context.expires, result["revision"])

    async def latch_hazard(self, context_id: str, provider_connection_id: str) -> None:
        _uuid4(context_id)
        _connection(provider_connection_id)
        result = await self._post(
            "/api/call-context/latch-hazard",
            {"callContextId": context_id, "providerConnectionId": provider_connection_id},
        )
        if (
            not isinstance(result, dict)
            or set(result) != {"outcome", "revision"}
            or result["outcome"] != "latched"
            or type(result["revision"]) is not int
            or result["revision"] < 2
        ):
            raise ValueError("invalid hazard latch response")

    async def open_orders(
        self, context: CallContext, provider_connection_id: str
    ) -> tuple[OpenOrder, ...]:
        _connection(provider_connection_id)
        _uuid4(context.context_id)
        result = await self._post(
            "/api/call-context/open-orders",
            {
                "callContextId": context.context_id,
                "providerConnectionId": provider_connection_id,
                "revision": context.revision,
            },
        )
        return _open_orders(result)

    async def _intake(
        self,
        path: str,
        context: CallContext,
        provider_connection_id: str,
        fields: dict[str, object],
        result_fields: set[str],
    ) -> tuple[CallContext, dict[str, object]]:
        _connection(provider_connection_id)
        _uuid4(context.context_id)
        result = await self._post(
            f"/api/call-context/{path}",
            {
                "callContextId": context.context_id,
                "providerConnectionId": provider_connection_id,
                "revision": context.revision,
                **fields,
            },
        )
        if (
            not isinstance(result, dict)
            or set(result) != {"revision", *result_fields}
            or type(result["revision"]) is not int
            or result["revision"] != context.revision + 1
        ):
            raise ValueError("invalid intake operation response")
        return CallContext(context.context_id, context.expires, result["revision"]), result

    async def set_issue(
        self, context: CallContext, provider_connection_id: str, description: str
    ) -> tuple[CallContext, int]:
        updated, result = await self._intake(
            "issue",
            context,
            provider_connection_id,
            {"description": description},
            {"issue_revision", "safety_revision"},
        )
        issue_revision, safety_revision = result["issue_revision"], result["safety_revision"]
        if (
            type(issue_revision) is not int
            or issue_revision < 1
            or type(safety_revision) is not int
            or safety_revision < 1
        ):
            raise ValueError("invalid issue response")
        return updated, issue_revision

    async def safety_event(
        self,
        context: CallContext,
        provider_connection_id: str,
        *,
        issue_revision: int,
        sequence: int,
        clearance: bool,
    ) -> CallContext:
        if type(clearance) is not bool:
            raise ValueError("invalid safety event")
        updated, result = await self._intake(
            "safety-clearance" if clearance else "safety-question",
            context,
            provider_connection_id,
            {"issueRevision": issue_revision, "sequence": sequence},
            {"safety_revision"},
        )
        if type(result["safety_revision"]) is not int or result["safety_revision"] < 1:
            raise ValueError("invalid safety response")
        return updated

    async def duplicate_snapshot(
        self, context: CallContext, provider_connection_id: str, issue_revision: int
    ) -> tuple[CallContext, DuplicateSnapshot]:
        updated, result = await self._intake(
            "duplicate-snapshot",
            context,
            provider_connection_id,
            {"issueRevision": issue_revision},
            {"snapshot", "orders"},
        )
        snapshot_id = result["snapshot"]
        _uuid4(snapshot_id)
        if not isinstance(snapshot_id, str):
            raise ValueError("invalid duplicate snapshot")
        return updated, DuplicateSnapshot(snapshot_id, _open_orders(result["orders"]))

    async def duplicate_result(
        self,
        context: CallContext,
        provider_connection_id: str,
        issue_revision: int,
        snapshot_id: str,
        result: Literal["clear", "duplicate", "unknown"],
    ) -> CallContext:
        _uuid4(snapshot_id)
        updated, _ = await self._intake(
            "duplicate-result",
            context,
            provider_connection_id,
            {"issueRevision": issue_revision, "snapshot": snapshot_id, "result": result},
            set(),
        )
        return updated

    async def review(
        self,
        context: CallContext,
        provider_connection_id: str,
        issue_revision: int,
        review_sequence: int,
        approval_sequence: int,
    ) -> CallContext:
        updated, _ = await self._intake(
            "review",
            context,
            provider_connection_id,
            {
                "issueRevision": issue_revision,
                "reviewSequence": review_sequence,
                "approvalSequence": approval_sequence,
            },
            set(),
        )
        return updated

    async def text_choice(
        self,
        context: CallContext,
        provider_connection_id: str,
        issue_revision: int,
        offer_sequence: int,
        decision_sequence: int,
        accept: bool,
    ) -> CallContext:
        updated, _ = await self._intake(
            "text-choice",
            context,
            provider_connection_id,
            {
                "issueRevision": issue_revision,
                "offerSequence": offer_sequence,
                "decisionSequence": decision_sequence,
                "accept": accept,
            },
            set(),
        )
        return updated

    async def create_order(
        self, context: CallContext, provider_connection_id: str, issue_revision: int
    ) -> CreatedOrder:
        _connection(provider_connection_id)
        _uuid4(context.context_id)
        result = await self._post(
            "/api/call-context/create-order",
            {
                "callContextId": context.context_id,
                "providerConnectionId": provider_connection_id,
                "revision": context.revision,
                "issueRevision": issue_revision,
            },
        )
        if (
            not isinstance(result, dict)
            or set(result) != {"outcome", "woId", "status"}
            or result["outcome"] != "confirmed"
            or not isinstance(result["woId"], str)
            or not result["woId"].strip()
            or len(result["woId"]) > 100
            or not isinstance(result["status"], str)
            or not result["status"].strip()
            or len(result["status"]) > 80
        ):
            raise ValueError("invalid create-order response")
        return CreatedOrder(result["woId"], result["status"])


def _open_orders(result: object) -> tuple[OpenOrder, ...]:
    if not isinstance(result, list):
        raise ValueError("invalid open-orders response")
    orders: list[OpenOrder] = []
    seen: set[str] = set()
    for item in result:
        if not isinstance(item, dict) or set(item) != {
            "woId", "description", "status", "createdAt", "updatedAt", "notes",
        }:
            raise ValueError("invalid open-order record")
        notes = item["notes"]
        if not isinstance(notes, str) or len(notes) > 512:
            raise ValueError("invalid open-order record")
        order_id, description, status = item["woId"], item["description"], item["status"]
        if (
            not isinstance(order_id, str)
            or not order_id.strip()
            or len(order_id) > 100
            or order_id in seen
            or not isinstance(description, str)
            or not description.strip()
            or len(description) > 512
            or not isinstance(status, str)
            or not status.strip()
            or len(status) > 80
        ):
            raise ValueError("invalid open-order record")
        seen.add(order_id)
        orders.append(OpenOrder(
            order_id, description, status,
            _timestamp(item["createdAt"]), _timestamp(item["updatedAt"]), notes,
        ))
    return tuple(orders)


def _timestamp(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("invalid order timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("invalid order timestamp")
    return parsed


class CallContextSession:
    """Serialize a single provider call's backend context lifecycle."""

    def __init__(self, call: Call, backend: CallContextBackend) -> None:
        if (
            call.closed.is_set()
            or call.greeting_outcome != "matched"
            or not is_valid_caller_phone(call.trusted_caller_phone)
            or call.connection_id is None
        ):
            raise ValueError("a matched, active provider call is required")
        _connection(call.connection_id)
        self._call = call
        self._backend = backend
        self._phone = call.trusted_caller_phone
        self._connection_id = call.connection_id
        self._idempotency_key = str(uuid4())
        self._context: CallContext | None = None
        self._open_attempted = False
        self._verification_uncertain = False
        self._intake_uncertain = False
        self._intake_needs_reset = False
        self._creation_pending: tuple[CallContext, int, int] | None = None
        self._confirmed_creation: str | None = None
        self._address_verified = False
        self._reference_address: CustomerAddress | None = None
        self._address_generation = 0
        self._remote_revocation_required = False
        self._hazard_latched = False
        self._closing = False
        self._closed = False
        self._close_receipt: str | None = None
        self._lock = asyncio.Lock()

    def belongs_to(self, call: Call) -> bool:
        return self._call is call and not self._closed and not self._closing

    @property
    def hazard_latched(self) -> bool:
        return self._hazard_latched

    @property
    def status_available(self) -> bool:
        return (
            not self._closing
            and not self._closed
            and not self._hazard_latched
            and not self._call.closed.is_set()
            and self._context is not None
            and self._context.expires > datetime.now(UTC)
            and self._address_verified
            and not self._verification_uncertain
            and not self._remote_revocation_required
        )

    @property
    def verified_address(self) -> CustomerAddress | None:
        return self._reference_address if self.status_available else None

    async def reference_address(self) -> CustomerAddress:
        await self.open()
        async with self._lock:
            context = self._context
            if (
                self._closing
                or self._closed
                or self._hazard_latched
                or self._call.closed.is_set()
                or context is None
                or context.expires <= datetime.now(UTC)
            ):
                raise ValueError("call context is not active")
            if self._reference_address is None:
                reference = await self._backend.reference_address(context, self._connection_id)
                if (
                    self._closing
                    or self._closed
                    or self._hazard_latched
                    or self._call.closed.is_set()
                    or context.expires <= datetime.now(UTC)
                ):
                    raise ValueError("call, hazard or expiry changed during address lookup")
                self._reference_address = reference
            return self._reference_address

    async def open(self) -> CallContext:
        async with self._lock:
            if self._closing or self._closed or self._hazard_latched or self._call.closed.is_set():
                raise ValueError("call context is closed")
            if self._context is None:
                self._open_attempted = True
                self._context = await self._backend.open(
                    self._phone, self._connection_id, self._idempotency_key
                )
            if self._hazard_latched:
                await self._backend.latch_hazard(self._context.context_id, self._connection_id)
                raise ValueError("hazard was detected while opening the call context")
            if self._call.closed.is_set() or self._closing:
                raise ValueError("call ended while opening its context")
            return self._context

    async def verify_address(
        self, *, street_number: str = "", street_name: str = "", city: str = ""
    ) -> bool:
        async with self._lock:
            if (
                self._closing
                or self._closed
                or self._hazard_latched
                or self._call.closed.is_set()
                or self._context is None
            ):
                raise ValueError("call context is not active")
            if self._verification_uncertain:
                raise ValueError("address verification outcome requires reconciliation")
            generation = self._address_generation
            await self._revoke_invalidated_locked()
            if (
                generation != self._address_generation
                or self._hazard_latched
                or self._closing
                or self._call.closed.is_set()
            ):
                raise ValueError("call, hazard or address changed before verification")
            self._verification_uncertain = True
            self._address_verified = False
            verified, self._context = await self._backend.verify_address(
                self._context,
                self._connection_id,
                street_number=street_number,
                street_name=street_name,
                city=city,
            )
            self._verification_uncertain = False
            if (
                self._call.closed.is_set()
                or self._closing
                or self._hazard_latched
                or generation != self._address_generation
            ):
                raise ValueError("call, hazard or address changed during verification")
            self._address_verified = verified
            return verified

    async def open_orders(self) -> tuple[OpenOrder, ...]:
        async with self._lock:
            if (
                self._closed
                or self._closing
                or self._hazard_latched
                or self._call.closed.is_set()
                or self._context is None
                or not self._address_verified
                or self._verification_uncertain
                or self._context.expires <= datetime.now(UTC)
            ):
                raise ValueError("verified call context is unavailable")
            generation = self._address_generation
            orders = await self._backend.open_orders(self._context, self._connection_id)
            if (
                self._call.closed.is_set()
                or self._closing
                or self._hazard_latched
                or generation != self._address_generation
                or self._context.expires <= datetime.now(UTC)
            ):
                raise ValueError("call, hazard, address or expiry changed during lookup")
            return orders

    async def _intake_step(
        self,
        operation: Callable[[CallContext, str], Awaitable[tuple[CallContext, _T]]],
        *,
        reset: bool = False,
        verified: bool = False,
    ) -> _T:
        async with self._lock:
            context = self._context
            if (
                self._closing
                or self._closed
                or self._hazard_latched
                or self._call.closed.is_set()
                or context is None
                or context.expires <= datetime.now(UTC)
                or self._intake_uncertain
                or self._creation_pending is not None
                or (self._intake_needs_reset and not reset)
                or (verified and not self.status_available)
            ):
                raise ValueError("intake operation is unavailable or requires reconciliation")
            generation = self._address_generation
            self._intake_uncertain = True
            updated, result = await operation(context, self._connection_id)
            self._context = updated
            self._intake_uncertain = False
            if reset:
                self._intake_needs_reset = False
            if (
                self._closing
                or self._closed
                or self._hazard_latched
                or self._call.closed.is_set()
                or updated.expires <= datetime.now(UTC)
                or generation != self._address_generation
            ):
                self._intake_needs_reset = True
                raise ValueError("call, hazard, address or expiry changed during intake")
            return result

    async def set_issue(self, description: str) -> int:
        return await self._intake_step(
            lambda context, connection: self._backend.set_issue(context, connection, description),
            reset=True,
        )

    async def safety_event(self, issue_revision: int, sequence: int, *, clearance: bool) -> None:
        async def submit(context: CallContext, connection: str) -> tuple[CallContext, None]:
            updated = await self._backend.safety_event(
                context,
                connection,
                issue_revision=issue_revision,
                sequence=sequence,
                clearance=clearance,
            )
            return updated, None

        await self._intake_step(submit)

    async def duplicate_snapshot(self, issue_revision: int) -> DuplicateSnapshot:
        return await self._intake_step(
            lambda context, connection: self._backend.duplicate_snapshot(
                context, connection, issue_revision
            ),
            verified=True,
        )

    async def duplicate_result(
        self,
        issue_revision: int,
        snapshot_id: str,
        result: Literal["clear", "duplicate", "unknown"],
    ) -> None:
        async def submit(context: CallContext, connection: str) -> tuple[CallContext, None]:
            updated = await self._backend.duplicate_result(
                context, connection, issue_revision, snapshot_id, result
            )
            return updated, None

        await self._intake_step(submit, verified=True)

    async def review(
        self, issue_revision: int, review_sequence: int, approval_sequence: int
    ) -> None:
        async def submit(context: CallContext, connection: str) -> tuple[CallContext, None]:
            updated = await self._backend.review(
                context, connection, issue_revision, review_sequence, approval_sequence
            )
            return updated, None

        await self._intake_step(submit, verified=True)

    async def text_choice(
        self, issue_revision: int, offer_sequence: int, decision_sequence: int, accept: bool
    ) -> None:
        async def submit(context: CallContext, connection: str) -> tuple[CallContext, None]:
            updated = await self._backend.text_choice(
                context, connection, issue_revision, offer_sequence, decision_sequence, accept
            )
            return updated, None

        await self._intake_step(submit, verified=True)

    async def create_order(self, issue_revision: int) -> CreatedOrder:
        async with self._lock:
            context = self._context
            if (
                not self.status_available
                or context is None
                or self._intake_uncertain
                or self._intake_needs_reset
            ):
                raise ValueError("order creation is unavailable or requires reconciliation")
            pending = self._creation_pending
            if pending is None:
                pending = (context, issue_revision, self._address_generation)
                self._creation_pending = pending
            elif pending[1] != issue_revision or pending[2] != self._address_generation:
                raise ValueError("previous order outcome requires reconciliation")
            try:
                result = await self._backend.create_order(
                    pending[0], self._connection_id, issue_revision
                )
            except (httpx.HTTPError, TimeoutError, ValueError, RuntimeError):
                raise
            if self._confirmed_creation is not None and self._confirmed_creation != result.order_id:
                raise ValueError("order creation result changed during reconciliation")
            self._confirmed_creation = result.order_id
            if (
                self._closing
                or self._closed
                or self._hazard_latched
                or self._call.closed.is_set()
                or pending[2] != self._address_generation
            ):
                await self._close_locked()
                raise ValueError("call, hazard or address changed during creation")
            updated = await self._backend.open(
                self._phone, self._connection_id, self._idempotency_key
            )
            self._context = updated
            if (
                self._closing
                or self._closed
                or self._hazard_latched
                or self._call.closed.is_set()
                or updated.expires <= datetime.now(UTC)
                or pending[2] != self._address_generation
            ):
                await self._close_locked()
                raise ValueError("call, hazard, address or expiry changed during creation")
            self._creation_pending = None
            self._confirmed_creation = None
            self._intake_needs_reset = True
            return result

    def invalidate_address(self) -> None:
        if self._address_verified or self._verification_uncertain:
            self._remote_revocation_required = True
        self._address_generation += 1
        self._address_verified = False

    def mark_hazard(self) -> None:
        self._hazard_latched = True
        self.invalidate_address()

    async def revoke_address(self) -> None:
        self.invalidate_address()
        async with self._lock:
            if (
                self._closing
                or self._closed
                or self._hazard_latched
                or self._call.closed.is_set()
                or self._context is None
            ):
                raise ValueError("call context is not active")
            if self._verification_uncertain:
                raise ValueError("address verification outcome requires reconciliation")
            self._verification_uncertain = True
            self._context = await self._backend.revoke_address(self._context, self._connection_id)
            self._verification_uncertain = False
            self._remote_revocation_required = False
            if self._closing or self._call.closed.is_set() or self._hazard_latched:
                raise ValueError("call ended or hazard was detected during address revocation")

    async def revoke_invalidated_address(self) -> None:
        async with self._lock:
            await self._revoke_invalidated_locked()

    async def _revoke_invalidated_locked(self) -> None:
        if not self._remote_revocation_required:
            return
        if self._closing or self._closed or self._hazard_latched or self._call.closed.is_set():
            return
        if self._context is None or self._verification_uncertain:
            raise ValueError("address revocation requires reconciliation")
        self._verification_uncertain = True
        self._context = await self._backend.revoke_address(self._context, self._connection_id)
        self._verification_uncertain = False
        self._remote_revocation_required = False

    async def latch_hazard(self) -> None:
        self.mark_hazard()
        context = self._context
        if self._closing or self._closed or context is None:
            raise ValueError("hazard detected without an active call context")
        await self._backend.latch_hazard(context.context_id, self._connection_id)

    async def reconcile(self) -> CallContext:
        async with self._lock:
            if (
                self._closing
                or self._closed
                or self._hazard_latched
                or self._call.closed.is_set()
                or not self._open_attempted
            ):
                raise ValueError("call context cannot be reconciled")
            uncertain = self._verification_uncertain
            intake_uncertain = self._intake_uncertain
            self._context = await self._backend.open(
                self._phone, self._connection_id, self._idempotency_key
            )
            self._verification_uncertain = False
            self._intake_uncertain = False
            self._intake_needs_reset |= intake_uncertain
            self._address_verified = False
            self._remote_revocation_required |= uncertain
            if self._call.closed.is_set() or self._closing or self._hazard_latched:
                raise ValueError("call ended or hazard was detected during reconciliation")
            return self._context

    async def close(self) -> str | None:
        self._closing = True
        self._reference_address = None
        self.invalidate_address()
        async with self._lock:
            if self._closed:
                return self._close_receipt
            return await self._close_locked()

    async def _close_locked(self) -> str | None:
        self._reference_address = None
        if self._context is None and self._open_attempted:
            self._context = await self._backend.open(
                self._phone, self._connection_id, self._idempotency_key
            )
        receipt = None
        if self._context is not None:
            try:
                receipt = await self._backend.close(self._context.context_id, self._connection_id)
            except (httpx.HTTPError, TimeoutError, ValueError, RuntimeError):
                if self._creation_pending is not None:
                    logger.warning(
                        "Call close could not reconcile the order outcome: call=%s",
                        self._call.diagnostic_id,
                    )
                raise
        if self._confirmed_creation is not None and receipt != self._confirmed_creation:
            raise ValueError("close receipt does not match confirmed order")
        if self._creation_pending is not None:
            logger.warning(
                "Pending order creation reconciled at call close: call=%s outcome=%s",
                self._call.diagnostic_id,
                "created" if receipt is not None else "not_created",
            )
        self._close_receipt = receipt
        self._context = None
        self._address_verified = False
        self._phone = ""
        self._connection_id = ""
        self._creation_pending = None
        self._confirmed_creation = None
        self._closed = True
        return receipt


def _meaningful_address_component(value: str) -> bool:
    normalized = " ".join(
        re.findall(
            r"[a-z0-9]+",
            "".join(
                character
                for character in unicodedata.normalize("NFKD", value)
                if not unicodedata.combining(character)
            ).casefold(),
        )
    )
    return bool(normalized) and normalized not in {
        "missing street number",
        "missing street name",
        "missing city",
        "n a",
        "none",
        "not available",
        "not provided",
        "unknown",
    }


def _uuid4(value: object) -> None:
    if not isinstance(value, str):
        raise ValueError("invalid context identifier")
    try:
        parsed = UUID(value)
    except ValueError:
        raise ValueError("invalid context identifier") from None
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("invalid context identifier")


def _connection(value: str) -> None:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 512
        or any(not 0x21 <= ord(character) <= 0x7E for character in value)
    ):
        raise ValueError("invalid provider connection identifier")
