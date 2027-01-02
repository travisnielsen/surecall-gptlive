from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from .call_context import CreatedOrder, CustomerAddress, OpenOrder
from .call_observer import SafetyAspect
from .intake import DuplicateResult
from .media import GuardedSend
from .messages import guidance, speakable, spoken, status_label
from .observation_state import ObservationDisposition
from .spoken_evidence import (
    CLOSE_QUESTION,
    HANDOFF_QUESTION,
    ISSUE_CLARIFICATION,
    NORMAL_GOODBYE,
    OFF_TOPIC_GOODBYE,
    SAFETY_QUESTION,
    SAFETY_RECHECK_QUESTION,
    TRANSFER_ANNOUNCEMENT,
    TRANSFER_FAILURE,
    issue_review_prompt,
)
from .workflow import CallWorkflow, WorkflowPhase, WorkflowSnapshot

logger = logging.getLogger(__name__)


class Directive(StrEnum):
    INTAKE = "intake"
    STATUS = "status"
    STATUS_UNAVAILABLE = "status_unavailable"
    SAFETY_QUESTION = "safety_question"
    CLARIFY = "clarify"
    CLARIFY_ISSUE = "clarify_issue"
    REDIRECT = "redirect"
    CLOSE_OFF_TOPIC = "close_off_topic"
    ANNOUNCE_TRANSFER = "announce_transfer"
    REVIEW_ISSUE = "review_issue"
    TEXT_OFFER = "text_offer"
    DUPLICATE = "duplicate"
    DUPLICATE_UNCERTAIN = "duplicate_uncertain"
    INTAKE_UNAVAILABLE = "intake_unavailable"
    NORMAL_GOODBYE = "normal_goodbye"
    TRANSFER_FAILURE = "transfer_failure"
    HANDOFF_QUESTION = "handoff_question"


_CONTENTS = {
    **{
        directive: guidance(directive.value)
        for directive in (
            Directive.INTAKE, Directive.STATUS, Directive.STATUS_UNAVAILABLE, Directive.CLARIFY,
            Directive.REDIRECT, Directive.DUPLICATE, Directive.DUPLICATE_UNCERTAIN,
            Directive.INTAKE_UNAVAILABLE,
        )
    },
    Directive.SAFETY_QUESTION: guidance("ask_exactly", text=SAFETY_QUESTION),
    Directive.CLARIFY_ISSUE: guidance("clarify_issue", issue_clarification=ISSUE_CLARIFICATION),
    Directive.CLOSE_OFF_TOPIC: OFF_TOPIC_GOODBYE,
    Directive.ANNOUNCE_TRANSFER: guidance(
        "announce_transfer", transfer_announcement=TRANSFER_ANNOUNCEMENT
    ),
    Directive.NORMAL_GOODBYE: NORMAL_GOODBYE,
    Directive.TRANSFER_FAILURE: guidance("say_exactly", text=TRANSFER_FAILURE),
    Directive.HANDOFF_QUESTION: guidance("ask_exactly", text=HANDOFF_QUESTION),
}


@dataclass(frozen=True, slots=True)
class OrderContext:
    """How work-order details are presented to the voice model."""

    timezone: ZoneInfo = ZoneInfo("America/Chicago")
    # Above this size only the current order is supplied in full.
    max_bytes: int = 2000


def _spoken_order_id(order_id: str) -> str | None:
    """Two groups of four digits; other ID shapes are not voiced."""
    if len(order_id) != 8 or not order_id.isdecimal():
        return None
    return f"{' '.join(order_id[:4])}, {' '.join(order_id[4:])}"


class LiveDirectives:
    """Send fixed workflow guidance; acceptance does not prove speech or playback."""

    def __init__(
        self, workflow: CallWorkflow, send: GuardedSend, *,
        delegation_id: Callable[[], str | None] | None = None,
        on_sent: Callable[[str], None] | None = None,
        order_context: OrderContext | None = None,
    ) -> None:
        self._workflow = workflow
        self._transport = send
        self._delegation_id = delegation_id or (lambda: None)
        self._on_sent = on_sent
        self._order_context = order_context or OrderContext()
        self._spoken_safety_revisions: set[int] = set()
        self._spoken_review_revisions: set[int] = set()
        self._street: str | None = None
        self._street_mentioned = False
        self._supplied_orders: tuple[OpenOrder, ...] | None = None
        self._reported: set[tuple[str, str, datetime | None] | None] = set()

    async def _send(
        self, event: dict[str, Any], allowed: Callable[[], bool], *, directive: str
    ) -> bool:
        call_id = self._workflow.snapshot.call_id
        outcome = "error"
        logger.debug(
            "Live directive requested: call=%s kind=%s event=%s delegation=%s",
            call_id, directive, event.get("event_id"), event.get("delegation_id"),
        )
        try:
            sent = await self._bounded_send(event, allowed)
            outcome = "sent" if sent else "suppressed"
            if sent and self._on_sent is not None:
                self._on_sent(directive)
            return sent
        finally:
            logger.debug(
                "Live directive completed: call=%s kind=%s event=%s delegation=%s outcome=%s",
                call_id, directive, event.get("event_id"), event.get("delegation_id"), outcome,
            )

    async def _bounded_send(self, event: dict[str, Any], allowed: Callable[[], bool]) -> bool:
        content = event["content"]
        if len(content.encode("utf-8")) <= 500:
            return await self._transport(event, allowed)
        if event["type"] == "session.commentary.append":
            # Part labels would be read aloud.
            raise ValueError("commentary content exceeds the delegation budget")
        chunks = []
        chunk = ""
        size = 0
        for character in content:
            width = len(character.encode("utf-8"))
            if size + width > 350:
                chunks.append(chunk)
                chunk, size = "", 0
            chunk += character
            size += width
        if chunk:
            chunks.append(chunk)
        identifier = event.get("event_id") or str(uuid4())
        for index, part in enumerate(chunks, start=1):
            prefix = guidance(
                "part_prefix", identifier=identifier, index=index, total=len(chunks)
            ) + guidance("part_final" if index == len(chunks) else "part_continue")
            # A UTF-8 byte ceiling conservatively bounds byte-tokenized content.
            bounded = prefix + part
            if len(bounded.encode("utf-8")) > 500:
                raise ValueError("client delegation content budget exceeded")
            if not await self._transport({
                **event, "content": bounded,
                "event_id": identifier if index == len(chunks) else str(uuid4()),
            }, allowed):
                return False
        return True

    async def checkpoint_unavailable(self, expected: WorkflowSnapshot) -> bool:
        return await self._send({
            "type": "session.thinking.append", "event_id": str(uuid4()),
            "delegation_id": self._delegation_id(),
            "content": guidance("checkpoint_unavailable"),
        }, lambda: self._workflow.snapshot == expected
           and expected.disposition not in {
               ObservationDisposition.CLOSED, ObservationDisposition.ESCALATE,
               ObservationDisposition.CLOSE_OFF_TOPIC,
           }, directive="checkpoint_unavailable")

    async def close_unresolved(self, expected: WorkflowSnapshot) -> bool:
        """Re-ask aloud when the caller's closing answer carried no usable decision."""
        # Commentary is spoken; thinking context here only prompted repeat delegations.
        return await self._send({
            "type": "session.commentary.append", "event_id": str(uuid4()),
            "delegation_id": self._delegation_id(), "content": CLOSE_QUESTION,
        }, lambda: self._workflow.snapshot == expected, directive="close_unresolved")

    async def verified_address(
        self, expected: WorkflowSnapshot, address: CustomerAddress, *, allowed: Callable[[], bool]
    ) -> bool:
        data = json.dumps({
            "street_number": address.street_number, "street_name": address.street_name,
            "city": address.city,
        }, ensure_ascii=True)
        sent = await self._send({
            "type": "session.thinking.append", "event_id": str(uuid4()), "delegation_id": None,
            "content": guidance("verified_address", data=data),
        }, lambda: self._workflow.snapshot == expected and expected.address.ready
           and expected.disposition is ObservationDisposition.CONTINUE and allowed(),
           directive="verified_address")
        if sent:
            self._street = speakable(f"{address.street_number} {address.street_name}")
            self._street_mentioned = False
        return sent

    async def order_created(
        self, expected: WorkflowSnapshot, order: CreatedOrder, *, allowed: Callable[[], bool]
    ) -> bool:
        def current() -> bool:
            snapshot = self._workflow.snapshot
            return (
                snapshot == expected
                and snapshot.phase is WorkflowPhase.INTAKE
                and snapshot.disposition is ObservationDisposition.CONTINUE
                and snapshot.pending is None
                and snapshot.address.ready
                and snapshot.intake.safety_cleared
                and snapshot.intake.duplicate is DuplicateResult.CLEAR
                and snapshot.intake.approved
                and snapshot.intake.text_updates is not None
                and allowed()
            )

        if not current():
            logger.debug(
                "Live directive suppressed: call=%s kind=order_created reason=state_or_gate",
                expected.call_id,
            )
            return False
        data = {"issue": expected.intake.description, "status": status_label(order.status)}
        if (number := _spoken_order_id(order.order_id)) is not None:
            data["work_order_id"] = number
        data = json.dumps(data, ensure_ascii=True)
        return await self._send(
            {
                "type": "session.thinking.append",
                "event_id": str(uuid4()),
                "delegation_id": self._delegation_id(),
                "content": guidance(
                    "order_created",
                    text_note=guidance("order_text_note") if expected.intake.text_updates else "",
                    follow_up=self._follow_up(),
                    data=data,
                ),
            },
            current,
            directive="order_created",
        )

    def _follow_up(self) -> str:
        return guidance("follow_up_ask", question=CLOSE_QUESTION)

    async def intake_prompt(
        self, directive: Directive, expected: WorkflowSnapshot, *, event_id: str
    ) -> bool:
        if directive not in {Directive.REVIEW_ISSUE, Directive.TEXT_OFFER}:
            raise ValueError("invalid intake prompt")
        try:
            parsed = UUID(event_id)
        except (TypeError, ValueError, AttributeError):
            raise ValueError("invalid Live directive ID") from None
        if parsed.version != 4 or str(parsed) != event_id:
            raise ValueError("invalid Live directive ID")
        commentary = False
        revision = expected.intake.issue_revision
        if directive is Directive.REVIEW_ISSUE:
            line = issue_review_prompt(
                expected.intake.description, revised=expected.intake.revised
            )
            # Commentary is spoken, so resends stay quiet. It also cannot be split into parts.
            commentary = (
                revision not in self._spoken_review_revisions and len(line.encode("utf-8")) <= 500
            )
            content = line if commentary else guidance(
                "say_quoted_text", quoted_text=json.dumps(line, ensure_ascii=True),
            )
        else:
            content = guidance("text_offer")

        def current() -> bool:
            snapshot = self._workflow.snapshot
            if (
                snapshot != expected
                or snapshot.phase is not WorkflowPhase.INTAKE
                or snapshot.disposition is not ObservationDisposition.CONTINUE
                or snapshot.pending is not None
                or not snapshot.intake.safety_cleared
                or snapshot.intake.duplicate is not DuplicateResult.CLEAR
            ):
                return False
            if directive is Directive.REVIEW_ISSUE:
                return snapshot.intake.review_sequence is None
            return snapshot.intake.approved and snapshot.intake.text_offer_sequence is None

        if not current():
            logger.debug(
                "Live directive suppressed: call=%s kind=%s reason=state_or_gate",
                expected.call_id, directive,
            )
            return False
        sent = await self._send(
            {
                "type": (
                    "session.commentary.append" if commentary else "session.thinking.append"
                ),
                "event_id": event_id,
                "delegation_id": self._delegation_id(),
                "content": content,
            },
            current,
            directive=directive.value,
        )
        if sent and directive is Directive.REVIEW_ISSUE:
            self._spoken_review_revisions.add(revision)
        return sent

    async def status(
        self,
        expected: WorkflowSnapshot,
        *,
        allowed: Callable[[], bool],
        order: OpenOrder | None = None,
        choices: tuple[OpenOrder, ...] = (),
        orders: tuple[OpenOrder, ...] = (),
        already_open: bool = False,
    ) -> bool:
        if order is not None and choices:
            raise ValueError("status cannot contain both a result and choices")
        line = None
        if order is not None:
            instruction = "status_existing" if already_open else "status_report"
            data = self._order_details(order)
            data["today"] = datetime.now(self._order_context.timezone).date().isoformat()
            if self._street is not None:
                data["street"] = self._street
            data["other_open_work_orders"] = sum(
                item.order_id != order.order_id for item in orders
            )
        elif choices:
            instruction = "status_choices"
            data = {"orders": [self._order_details(item) for item in choices]}
        else:
            data = {"orders": []}
            instruction = "status_no_orders"
            line = (
                spoken("status_no_orders") if self._street is None or self._street_mentioned
                else spoken("status_no_orders_at_street", street=self._street)
            )
            line = f"{line} {CLOSE_QUESTION}"
        encoded = json.dumps(data, ensure_ascii=True)
        if len(encoded) > 16000:
            raise ValueError("status result exceeds the Live directive limit")

        def current() -> bool:
            snapshot = self._workflow.snapshot
            return (
                snapshot == expected
                and snapshot.phase is WorkflowPhase.STATUS
                and snapshot.disposition is ObservationDisposition.CONTINUE
                and snapshot.pending is None
                and snapshot.address.ready
                and allowed()
            )

        if not current():
            logger.debug(
                "Live directive suppressed: call=%s kind=status_report reason=state_or_gate",
                expected.call_id,
            )
            return False
        follow_up = "" if choices else self._follow_up()
        report = None if order is None else (order.order_id, order.status, order.updated_at)
        if not choices and report in self._reported:
            instruction, line = "status_follow_up", None
            content = guidance("status_follow_up", follow_up=follow_up)
        else:
            content = line if line is not None else guidance(
                "status_data",
                instruction=guidance(instruction), follow_up=follow_up, data=encoded,
            )
        sent = await self._send(
            {
                "type": (
                    "session.thinking.append" if line is None else "session.commentary.append"
                ),
                "event_id": str(uuid4()),
                "delegation_id": self._delegation_id(),
                "content": content,
            },
            current,
            directive=instruction,
        )
        if sent and not choices:
            self._reported.add(report)
            self._street_mentioned = True
        # Sent after the report so that it never delays what the caller hears.
        if sent and len(orders) > 1 and orders != self._supplied_orders:
            if await self._send(
                {
                    "type": "session.thinking.append", "event_id": str(uuid4()),
                    "delegation_id": None,
                    "content": self._order_facts(order or orders[0], orders),
                },
                current,
                directive="order_facts",
            ):
                self._supplied_orders = orders
        return sent

    def _order_details(self, order: OpenOrder) -> dict[str, object]:
        details: dict[str, object] = {
            "description": speakable(order.description), "status": status_label(order.status),
        }
        if (number := _spoken_order_id(order.order_id)) is not None:
            details["work_order_id"] = number
        for key, moment in (("created", order.created_at), ("last_updated", order.updated_at)):
            if moment is not None:
                details[key] = moment.astimezone(self._order_context.timezone).date().isoformat()
        if note := speakable(order.notes):
            details["note"] = note
        return details

    def _order_facts(self, current: OpenOrder, orders: tuple[OpenOrder, ...]) -> str:
        """Every order in full while it fits; otherwise the current one and creation dates."""
        details = [self._order_details(item) for item in orders]
        data = json.dumps({"orders": details}, ensure_ascii=True)
        key = "order_facts"
        if len(data) > self._order_context.max_bytes:
            key = "order_facts_summary"
            data = json.dumps({
                "current_order": self._order_details(current),
                "other_orders": [
                    {"created": detail.get("created", "unknown")}
                    for item, detail in zip(orders, details, strict=True)
                    if item.order_id != current.order_id
                ],
            }, ensure_ascii=True)
        return guidance(key, count=len(orders), data=data)

    async def append(
        self, directive: Directive, expected: WorkflowSnapshot, *, event_id: str | None = None,
        duplicate_orders: tuple[OpenOrder, ...] = (),
        missing_safety: tuple[SafetyAspect, ...] = (),
    ) -> bool:
        if not isinstance(directive, Directive):
            raise ValueError("invalid workflow directive")
        if directive in {Directive.REVIEW_ISSUE, Directive.TEXT_OFFER}:
            raise ValueError("intake prompts require their dedicated operation")
        if event_id is not None:
            try:
                parsed = UUID(event_id)
            except (TypeError, ValueError, AttributeError):
                raise ValueError("invalid Live directive ID") from None
            if parsed.version != 4 or str(parsed) != event_id:
                raise ValueError("invalid Live directive ID")

        def current() -> bool:
            snapshot = self._workflow.snapshot
            if directive in {Directive.ANNOUNCE_TRANSFER, Directive.TRANSFER_FAILURE}:
                return snapshot.call_id == expected.call_id and (
                    (
                        expected.disposition is ObservationDisposition.ESCALATE
                        and snapshot.disposition is ObservationDisposition.ESCALATE
                    )
                    or (
                        expected.phase is WorkflowPhase.TRANSFERRING
                        and (
                            snapshot.disposition is ObservationDisposition.ESCALATE
                            or (
                                snapshot.phase is WorkflowPhase.TRANSFERRING
                                and snapshot.disposition is not ObservationDisposition.CLOSED
                            )
                        )
                    )
                )
            if (
                snapshot.call_id != expected.call_id
                or snapshot.revision != expected.revision
                or snapshot.change_number != expected.change_number
                or snapshot.phase != expected.phase
                or snapshot.disposition != expected.disposition
            ):
                return False
            if directive is Directive.CLARIFY:
                return snapshot.disposition is ObservationDisposition.CLARIFY
            if directive is Directive.CLOSE_OFF_TOPIC:
                return snapshot.disposition is ObservationDisposition.CLOSE_OFF_TOPIC
            if snapshot.disposition is not ObservationDisposition.CONTINUE or snapshot.pending:
                return False
            if directive is Directive.REDIRECT:
                return 0 < snapshot.off_topic_streak < 3
            if directive in {
                Directive.STATUS,
                Directive.STATUS_UNAVAILABLE,
            }:
                return snapshot.phase is WorkflowPhase.STATUS
            if directive is Directive.HANDOFF_QUESTION:
                return (
                    snapshot.phase is WorkflowPhase.HANDOFF
                    and snapshot.handoff_question_sequence is None
                )
            if directive is Directive.NORMAL_GOODBYE:
                return snapshot.phase is WorkflowPhase.FINISHING
            if directive is Directive.INTAKE:
                return snapshot.phase is WorkflowPhase.INTAKE
            if directive is Directive.CLARIFY_ISSUE:
                return snapshot.phase is WorkflowPhase.INTAKE
            if directive in {
                Directive.DUPLICATE,
                Directive.DUPLICATE_UNCERTAIN,
                Directive.INTAKE_UNAVAILABLE,
            }:
                return snapshot.phase is WorkflowPhase.INTAKE
            return (
                directive is Directive.SAFETY_QUESTION
                and snapshot.phase is WorkflowPhase.INTAKE
                and snapshot.intake.issue_revision > 0
            )

        if not current():
            logger.debug(
                "Live directive suppressed: call=%s kind=%s reason=state_or_gate",
                expected.call_id, directive,
            )
            return False
        content = _CONTENTS[directive]
        if directive is Directive.DUPLICATE_UNCERTAIN and duplicate_orders:
            content = guidance("duplicate_uncertain_details", data=json.dumps({
                "reported_issue": expected.intake.description,
                "existing_issues": [order.description for order in duplicate_orders],
            }, ensure_ascii=True))
        if directive in {Directive.INTAKE, Directive.STATUS}:
            missing = []
            if not expected.address.ready:
                missing.append(guidance("missing_address"))
            if directive is Directive.INTAKE and not expected.intake.description:
                missing.append(guidance("missing_issue"))
            content += (
                guidance("stage_context", stage=expected.phase.value)
                + (
                    guidance("ask_missing", missing=", ".join(missing))
                    if missing
                    else guidance("wait_for_result")
                )
                + guidance("multiple_facts")
            )
        # Commentary is spoken promptly; thinking is quiet context.
        commentary = directive in {Directive.NORMAL_GOODBYE, Directive.CLOSE_OFF_TOPIC}
        revision = expected.intake.issue_revision
        safety_question = (
            SAFETY_RECHECK_QUESTION
            if any(previous < revision for previous in self._spoken_safety_revisions)
            else SAFETY_QUESTION
        )
        if directive is Directive.SAFETY_QUESTION:
            content = guidance("ask_exactly", text=safety_question)
            if missing_safety:
                content = guidance(
                    "safety_missing", aspects=", ".join(
                        aspect.replace("_", " ") for aspect in missing_safety
                    ),
                )
        if (
            directive is Directive.SAFETY_QUESTION
            and not missing_safety
            and expected.intake.safety_question_sequence is None
            and revision not in self._spoken_safety_revisions
        ):
            # Later resends stay quiet so the question is not repeated aloud.
            commentary, content = True, safety_question
        sent = await self._send(
            {
                "type": (
                    "session.commentary.append" if commentary else "session.thinking.append"
                ),
                "event_id": event_id if event_id is not None else str(uuid4()),
                "delegation_id": self._delegation_id(),
                "content": content,
            },
            current,
            directive=directive.value,
        )
        if sent and directive is Directive.SAFETY_QUESTION:
            self._spoken_safety_revisions.add(revision)
        return sent
