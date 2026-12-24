from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from uuid import UUID

from opentelemetry.trace import get_current_span
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

logger = logging.getLogger("surecall.diagnostics")

_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
_ID_HEADERS = (
    "mcp-session-id",
    "x-ms-call-id",
    "x-ms-conversation-id",
    "x-ms-client-request-id",
    "x-ms-correlation-id",
    "x-ms-correlation-request-id",
    "x-request-id",
)
_PHONE_HEADERS = (
    "x-ms-caller-id",
    "x-ms-caller-phone-number",
    "x-caller-id",
    "x-caller-phone-number",
)
_PRESENCE_HEADERS = (
    "baggage",
    "tracestate",
    "x-ms-foundry-baggage",
    "traceparent",
    *_ID_HEADERS,
    *_PHONE_HEADERS,
)
_META_IDS = frozenset(
    {"callid", "conversationid", "sessionid", "requestid", "correlationid", "traceid"}
)
_META_PHONES = frozenset({"callerid", "callerphone", "callerphonenumber", "phonenumber"})
_SAFE_META_NAME = re.compile(
    r"(?i)^(?:call|caller|conversation|session|request|correlation|trace|phone|telephony|"
    r"communication|context|id|number|source|from|azure|ms|foundry|agent|client|x|[._/-])+$"
)
_PHONE = re.compile(r"\+?[1-9][0-9]{6,14}\Z")


def configure_logging() -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    if level not in _LEVELS:
        raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR, or CRITICAL")
    app_logger = logging.getLogger("surecall")
    app_logger.setLevel(level)
    logging.getLogger("mcp").setLevel(max(logging.INFO, logging.getLevelName(level)))
    if not app_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        app_logger.addHandler(handler)
    app_logger.propagate = False


def _uuid(value: object) -> str | None:
    if not isinstance(value, str) or len(value) not in (32, 36):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _phone(value: object) -> str | None:
    return value if isinstance(value, str) and _PHONE.fullmatch(value) else None


def request_metadata(headers: Mapping[str, str]) -> dict[str, object]:
    candidates = sorted(
        name for name in headers if len(name) <= 80 and _SAFE_META_NAME.fullmatch(name)
    )[:50]
    result: dict[str, object] = {
        "headers_present": sorted(
            {name for name in _PRESENCE_HEADERS if name in headers} | set(candidates)
        ),
        "identifiers": {},
    }
    identifiers: dict[str, str] = {}
    for name in _ID_HEADERS:
        if value := _uuid(headers.get(name)):
            identifiers[name] = value
    for name in _PHONE_HEADERS:
        if value := _phone(headers.get(name)):
            identifiers[name] = value
    incoming = get_current_span(TraceContextTextMapPropagator().extract(headers)).get_span_context()
    if incoming.is_valid:
        identifiers["trace_id"] = f"{incoming.trace_id:032x}"
        identifiers["parent_span_id"] = f"{incoming.span_id:016x}"
    result["identifiers"] = identifiers
    return result


def tool_metadata(extra: Mapping[str, object]) -> list[dict[str, str]]:
    fields: list[dict[str, str]] = []

    def collect(values: Mapping[str, object], prefix: str = "", depth: int = 0) -> None:
        for key, value in values.items():
            if len(fields) >= 50:
                break
            if not isinstance(key, str) or len(key) > 80 or not _SAFE_META_NAME.fullmatch(key):
                continue
            name = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict) and depth < 2:
                collect(value, name, depth + 1)
                continue
            normalized = re.sub(r"[^a-z]", "", key.lower())
            identifier = _uuid(value) if normalized in _META_IDS else None
            if normalized in _META_PHONES:
                identifier = _phone(value)
            field = {"name": name, "type": type(value).__name__}
            if identifier is not None:
                field["value"] = identifier
            fields.append(field)

    collect(extra)
    return fields


def debug_event(event: str, **fields: object) -> None:
    logger.debug("%s %s", event, json.dumps(fields, sort_keys=True))
