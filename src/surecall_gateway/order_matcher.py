from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal

from azure.ai.projects.aio import AIProjectClient
from openai import APIError, AsyncOpenAI
from pydantic import BaseModel, ConfigDict, ValidationError

from .call_context import OpenOrder
from .semantic import SemanticInferenceError
from .telemetry import GatewayTelemetry


class OrderMatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    outcome: Literal["match", "no_match", "ambiguous"]
    matched_order_ids: list[str]


@dataclass(frozen=True, slots=True)
class OrderMatchInput:
    call_id: str
    purpose: Literal["duplicate", "selection"]
    query: str = field(repr=False)
    orders: tuple[OpenOrder, ...] = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not self.call_id.strip()
            or len(self.call_id) > 128
            or self.purpose not in {"duplicate", "selection"}
            or not self.query.strip()
            or len(self.query) > 512
            or len(self.orders) > 25
        ):
            raise ValueError("invalid order match input")
        identifiers: set[str] = set()
        for order in self.orders:
            if (
                not order.order_id.strip()
                or len(order.order_id) > 100
                or order.order_id in identifiers
                or not order.description.strip()
                or len(order.description) > 512
            ):
                raise ValueError("invalid order match candidate")
            identifiers.add(order.order_id)


class OrderMatcher:
    """Propose semantic order matches; results do not authorize actions."""

    def __init__(
        self,
        client: AsyncOpenAI,
        *,
        agent_name: str,
        agent_version: str,
        timeout: float = 30,
        max_concurrency: int = 2,
        telemetry: GatewayTelemetry | None = None,
    ) -> None:
        if (
            not agent_name.strip()
            or agent_name != agent_name.strip()
            or not agent_version.isdecimal()
            or int(agent_version) < 1
            or timeout <= 0
            or max_concurrency < 1
        ):
            raise ValueError("invalid order matcher configuration")
        self._client = client
        self._agent_name = agent_name
        self._agent_version = agent_version
        self._timeout = timeout
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._telemetry = telemetry

    async def match(self, source: OrderMatchInput) -> OrderMatch:
        if not source.orders:
            return OrderMatch(outcome="no_match", matched_order_ids=[])
        if self._telemetry is None or not self._telemetry.enabled:
            return await self._match(source)
        with self._telemetry.span(
            "gateway.semantic.order_match",
            call_id=source.call_id,
            agent_name=self._agent_name,
            agent_version=self._agent_version,
            schema_version="order-match/v1",
        ):
            return await self._match(source)

    async def _match(self, source: OrderMatchInput) -> OrderMatch:
        payload = json.dumps(
            {
                "purpose": source.purpose,
                "query": source.query,
                "orders": [
                    {"order_id": order.order_id, "description": order.description}
                    for order in source.orders
                ],
            },
            ensure_ascii=False,
        )
        if len(payload) > 20000:
            raise ValueError("order match input exceeds the limit")
        try:
            async with asyncio.timeout(self._timeout), self._semaphore:
                response = await self._client.responses.create(
                    input=payload,
                    store=False,
                    max_output_tokens=4096,
                    extra_body={
                        "agent_reference": {
                            "type": "agent_reference",
                            "name": self._agent_name,
                            "version": self._agent_version,
                        }
                    },
                )
        except TimeoutError:
            raise SemanticInferenceError("Order matching timed out") from None
        except APIError:
            raise SemanticInferenceError("Order matching service request failed") from None
        if response.status != "completed":
            raise SemanticInferenceError("Order matching response was not completed")
        for item in response.output:
            if item.type == "message" and any(part.type == "refusal" for part in item.content):
                raise SemanticInferenceError("Order matching was refused")
        if len(response.output_text) > 4096:
            raise SemanticInferenceError("Order matching response exceeded the limit")
        try:
            result = OrderMatch.model_validate_json(response.output_text)
        except ValidationError:
            raise SemanticInferenceError("Order matching response was invalid") from None
        known = {order.order_id for order in source.orders}
        ids = result.matched_order_ids
        if (
            len(ids) != len(set(ids))
            or any(item not in known for item in ids)
            or (result.outcome == "match" and not ids)
            or (result.outcome != "match" and bool(ids))
        ):
            raise SemanticInferenceError("Order matching result was inconsistent") from None
        return result


@asynccontextmanager
async def project_order_matcher(
    project: AIProjectClient,
    *,
    agent_name: str,
    agent_version: str,
    telemetry: GatewayTelemetry | None = None,
) -> AsyncIterator[OrderMatcher]:
    async with project.get_openai_client(max_retries=0) as client:
        yield OrderMatcher(
            client,
            agent_name=agent_name,
            agent_version=agent_version,
            telemetry=telemetry,
        )
