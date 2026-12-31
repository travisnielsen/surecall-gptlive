#!/usr/bin/env python3
"""Print one call's voice agent, gateway and observer spans from Application Insights.

Needs only the standard library and a signed-in Azure CLI.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parents[4]
_ENV_FILE = _REPO / "src" / "gateway" / ".env"
_SESSION_ID = re.compile(r"live_[A-Za-z0-9_-]{1,59}")
_TRACE_ID = re.compile(r"[0-9a-f]{32}")
_CALL_ID = re.compile(r"[0-9a-f]{16}")
_APP_ID = re.compile(r"[0-9a-fA-F-]{36}")
_SPAN_TABLES = "union dependencies, requests"
_MAX_TEXT = 240

Row = dict[str, Any]


def app_id_from_environment() -> str | None:
    if os.environ.get("APPINSIGHTS_APP_ID"):
        return os.environ["APPINSIGHTS_APP_ID"]
    connection = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING", "")
    if not connection and _ENV_FILE.is_file():
        for line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith("APPLICATIONINSIGHTS_CONNECTION_STRING="):
                connection = line.split("=", 1)[1]
    match = re.search(r"ApplicationId=([0-9a-fA-F-]{36})", connection)
    return match.group(1) if match else None


def query(app_id: str, since: str, kql: str) -> list[Row]:
    result = subprocess.run(
        [
            "az", "monitor", "app-insights", "query", "--app", app_id,
            "--offset", since, "--analytics-query", kql, "--output", "json",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise SystemExit(f"Application Insights query failed: {result.stderr.strip()}")
    table = json.loads(result.stdout)["tables"][0]
    names = [column["name"] for column in table["columns"]]
    rows = [dict(zip(names, values, strict=True)) for values in table["rows"]]
    for row in rows:
        dimensions = row.get("customDimensions")
        if dimensions is None or isinstance(dimensions, str):
            row["customDimensions"] = json.loads(dimensions or "{}")
    return rows


def resolve_session(app_id: str, since: str, identifier: str) -> str | None:
    """Return the Live session, or None for a call ID whose call never reached one."""
    if _SESSION_ID.fullmatch(identifier):
        return identifier
    if _TRACE_ID.fullmatch(identifier):
        condition = f'operation_Id == "{identifier}"'
    elif _CALL_ID.fullmatch(identifier):
        condition = f'tostring(customDimensions["app.call.id"]) == "{identifier}"'
    else:
        raise SystemExit("Expected a live_ session ID, 32-hex trace ID or 16-hex gateway call ID")
    rows = query(
        app_id,
        since,
        f"{_SPAN_TABLES} | where {condition} "
        '| extend session = coalesce(tostring(customDimensions["session.id"]), '
        'tostring(customDimensions["gen_ai.conversation.id"])) '
        "| where isnotempty(session) | distinct session",
    )
    sessions = [row["session"] for row in rows if _SESSION_ID.fullmatch(row["session"])]
    if not sessions and _CALL_ID.fullmatch(identifier):
        return None
    if len(sessions) != 1:
        raise SystemExit(
            f"Found {len(sessions)} sessions for {identifier}. Try a longer --since, "
            "or use the voice agent trace ID (observer traces from older builds are unlinked)."
        )
    return sessions[0]


def list_calls(app_id: str, since: str, limit: int) -> None:
    rows = query(
        app_id,
        since,
        f'{_SPAN_TABLES} | where name startswith "conversation " '
        f"| top {limit} by timestamp desc "
        "| project timestamp, duration, operation_Id, customDimensions",
    )
    if not rows:
        print("No voice conversations found; try a longer --since.")
    for row in rows:
        dimensions = row["customDimensions"]
        print(
            f"{row['timestamp'][:19]}Z  {row['duration'] / 1000:6.1f}s  "
            f"trace={row['operation_Id']}  session={dimensions.get('session.id')}  "
            f"close={dimensions.get('microsoft.foundry.voice.close.reason')}"
        )


def fetch_timeline(app_id: str, since: str, session: str) -> list[Row]:
    projection = (
        "| project timestamp, duration, name, success, operation_Id, id, customDimensions "
        "| order by timestamp asc"
    )
    belongs = (
        f'tostring(customDimensions["session.id"]) == "{session}" '
        f'or tostring(customDimensions["gen_ai.conversation.id"]) == "{session}"'
    )
    rows = query(app_id, since, f"{_SPAN_TABLES} | where {belongs} {projection}")
    if not rows:
        raise SystemExit(f"No spans for {session}; try a longer --since.")

    gateway_traces = {
        row["operation_Id"]
        for row in rows
        if "gen_ai.conversation.id" in row["customDimensions"]
    }
    if gateway_traces:
        traces = ", ".join(f'"{trace}"' for trace in sorted(gateway_traces))
        known = {row["id"] for row in rows}
        linked = query(
            app_id, since, f"{_SPAN_TABLES} | where operation_Id in ({traces}) {projection}"
        )
        rows += [row for row in linked if row["id"] not in known]
    else:
        # Calls made before trace linking can only be matched by time.
        start = min(_time(row) for row in rows) - timedelta(seconds=2)
        end = max(_time(row) + timedelta(milliseconds=row["duration"]) for row in rows)
        end += timedelta(seconds=5)
        matched = query(
            app_id,
            since,
            f"{_SPAN_TABLES} | where timestamp between "
            f"(datetime({start.isoformat()}) .. datetime({end.isoformat()})) "
            '| where tostring(customDimensions["gen_ai.operation.name"]) '
            'in ("invoke_agent", "chat") '
            '| where tostring(customDimensions["gen_ai.agent.name"]) '
            f'!contains "voice" {projection}',
        )
        for row in matched:
            row["time_matched"] = True
        rows += matched
    return sorted(rows, key=_time)


def fetch_logs(
    app_id: str, since: str, *, session: str | None, traces: set[str], calls: set[str]
) -> list[Row]:
    """Return exported gateway log lines as timeline rows."""
    # Lines written outside the call's span, such as before answering, name only the call ID.
    conditions = [f'message contains "call={call}"' for call in sorted(calls)]
    if session:
        conditions.append(f'tostring(customDimensions["gen_ai.conversation.id"]) == "{session}"')
    if traces:
        conditions.append(
            "operation_Id in (" + ", ".join(f'"{trace}"' for trace in sorted(traces)) + ")"
        )
    rows = query(
        app_id,
        since,
        f"traces | where {' or '.join(conditions)} "
        "| project timestamp, message, severityLevel, operation_Id, customDimensions "
        "| order by timestamp asc",
    )
    for row in rows:
        row.update(log=True, duration=0, name="log", success=None)
    return rows


def _time(row: Row) -> datetime:
    # App Insights returns seven fractional digits; datetime accepts six.
    text = re.sub(r"(\.\d{6})\d+", r"\1", row["timestamp"]).replace("Z", "+00:00")
    return datetime.fromisoformat(text)


def _messages(raw: str) -> str:
    try:
        messages = json.loads(raw)
        return " ".join(
            part.get("content", "") for message in messages for part in message["parts"]
        ).strip()
    except (ValueError, TypeError, KeyError, AttributeError):
        return raw


def describe(row: Row) -> tuple[str, str]:
    """Return the source label and a one-line summary for a span or log line."""
    d = row["customDimensions"]
    name = row["name"]
    if row.get("log"):
        level = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")[int(row["severityLevel"])]
        return "log", f"{level} {row['message']}"
    if "session.id" in d:
        operation = d.get("gen_ai.operation.name", name)
        if operation == "audio_input":
            offset = int(d.get("microsoft.foundry.voice.audio.input.start_offset_ms", 0))
            text = _messages(d.get("gen_ai.input.messages", ""))
            return "voice", f"caller @{offset / 1000:.1f}s  {text}"
        if operation == "audio_output":
            offset = int(d.get("microsoft.foundry.voice.audio.output.start_offset_ms", 0))
            text = _messages(d.get("gen_ai.output.messages", ""))
            return "voice", f"agent  @{offset / 1000:.1f}s  {text}"
        if operation == "delegation":
            offset = int(d.get("microsoft.foundry.voice.delegation.native_offset_ms", 0))
            return "voice", (
                f"delegation @{offset / 1000:.1f}s "
                f"{d.get('microsoft.foundry.voice.delegation.id')} "
                f"status={d.get('microsoft.foundry.voice.delegation.status')} "
                f"output={d.get('microsoft.foundry.voice.delegation.output', '')}"
            )
        return "voice", (
            f"{operation} close={d.get('microsoft.foundry.voice.close.reason')} "
            f"usage={d.get('microsoft.foundry.voice.usage.seconds')}s"
        )
    if name.startswith("gateway."):
        details = [name]
        for key, label in (
            ("app.delegation.id", "delegation"),
            ("app.directive", "directive"),
            ("app.checkpoint", "checkpoint"),
            ("app.inference.purpose", "purpose"),
            ("app.inference.request_ms", "request_ms"),
            ("app.outcome", "outcome"),
            ("app.call.end_reason", "end_reason"),
            ("app.call.control_state", "control_state"),
            ("app.media.input_frames", "input_frames"),
            ("app.media.input_silence_inserted", "silence_inserted"),
            ("app.delegation.since_caller_transcript_ms", "since_caller_transcript_ms"),
            ("gen_ai.response.id", "response"),
        ):
            if key in d:
                details.append(f"{label}={d[key]}")
        return "gateway", " ".join(details)
    details = [name]
    for key, label in (
        ("gen_ai.usage.input_tokens", "in"),
        ("gen_ai.usage.cache_read.input_tokens", "cached"),
        ("gen_ai.usage.output_tokens", "out"),
    ):
        if key in d:
            details.append(f"{label}={d[key]}")
    # The chat child repeats the agent span's content, so show it once.
    if d.get("gen_ai.operation.name") == "invoke_agent" and "gen_ai.output.messages" in d:
        details.append(_messages(d["gen_ai.output.messages"]))
    label = "observer?" if row.get("time_matched") else "observer"
    return label, " ".join(details)


def print_timeline(rows: list[Row], session: str, full: bool) -> None:
    start = _time(rows[0])
    described = [(row, *describe(row)) for row in rows]
    print(f"session={session}  start={rows[0]['timestamp'][:19]}Z")
    for source in ("voice", "gateway", "observer"):
        traces = sorted(
            {row["operation_Id"] for row, label, _ in described if label.startswith(source)}
        )
        print(f"{source} traces: {', '.join(traces) or 'none'}")
    print(f"gateway log lines: {sum(label == 'log' for _, label, _ in described)}")
    print("\n   +sec  took_ms  source     event")
    for row, source, summary in described:
        summary = " ".join(summary.split())
        if not full and len(summary) > _MAX_TEXT:
            summary = summary[:_MAX_TEXT] + "…"
        failed = " FAILED" if str(row.get("success")).lower() == "false" else ""
        print(
            f"{(_time(row) - start).total_seconds():7.2f} {row['duration']:8.0f}  "
            f"{source:<9}  {summary}{failed}"
        )
    print(
        "\n+sec is the span's recorded time. @s is the voice media timeline, which can drift "
        "from it by several seconds."
    )
    if any(row.get("time_matched") for row in rows):
        print("observer? spans are unlinked and matched by time only; check them before relying.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Print one call's spans as a single timeline.")
    parser.add_argument(
        "identifier", nargs="?", help="voice/gateway trace ID, live_ session ID or gateway call ID"
    )
    parser.add_argument("--list", action="store_true", help="list recent calls")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--since", default="48h", help="lookback, e.g. 3h or 7d")
    parser.add_argument("--app", help="Application Insights application ID")
    parser.add_argument("--full", action="store_true", help="do not truncate content")
    parser.add_argument("--json", action="store_true", help="print raw spans and log lines")
    parser.add_argument("--no-logs", action="store_true", help="omit gateway log lines")
    args = parser.parse_args()
    if bool(args.identifier) == args.list:
        parser.error("provide an identifier or --list")
    app_id = args.app or app_id_from_environment()
    if not app_id or not _APP_ID.fullmatch(app_id):
        parser.error("set --app, APPINSIGHTS_APP_ID or the gateway connection string")
    if args.list:
        list_calls(app_id, args.since, args.limit)
        return 0
    session = resolve_session(app_id, args.since, args.identifier)
    rows = fetch_timeline(app_id, args.since, session) if session else []
    if not args.no_logs:
        traces = {
            row["operation_Id"]
            for row in rows
            if "gen_ai.conversation.id" in row["customDimensions"]
        }
        calls = {row["customDimensions"].get("app.call.id") for row in rows}
        if not session:
            calls.add(args.identifier)
        calls = {call for call in calls if call and _CALL_ID.fullmatch(call)}
        if session or calls:
            logs = fetch_logs(app_id, args.since, session=session, traces=traces, calls=calls)
            rows = sorted(rows + logs, key=_time)
    if not rows:
        raise SystemExit(f"Nothing found for {args.identifier}; try a longer --since.")
    if args.json:
        json.dump(rows, sys.stdout, indent=2)
        print()
    else:
        print_timeline(rows, session or "none", args.full)
    return 0


if __name__ == "__main__":
    sys.exit(main())
