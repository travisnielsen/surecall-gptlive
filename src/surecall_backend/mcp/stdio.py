"""Stdio-only MCP experiment. One process represents one test call."""

from collections.abc import Callable
from dataclasses import asdict

from mcp.server.fastmcp import FastMCP

from ..backend.lookup import Caller, InMemoryLookup, WorkOrder
from ..backend.policy import ExperimentPolicy
from ..backend.session import AgentSession, LookupOutcome

_policy = ExperimentPolicy()
_policy.start_call("test-call")
_lookup = InMemoryLookup(
    {
        "10000001": WorkOrder(
            wo_id="10000001", status="OPEN", description="Example door fault",
            created_at="2026-01-05T15:00:00+00:00", updated_at="2026-01-06T15:00:00+00:00",
            notes="Technician visit requested.",
        )
    },
    (Caller("12045550100", "TEST-UNIT", ("10000001",)),),
)
_session = AgentSession(_policy, _lookup, "test-call")
server = FastMCP(
    "surecall",
    instructions=(
        "Isolated experiment only. No work orders can be created, "
        "and a handoff directive does not mean a call was transferred."
    ),
)


def _lookup_response(
    invoke: Callable[[Callable[[LookupOutcome], None]], None],
) -> dict[str, object]:
    received: list[LookupOutcome] = []
    invoke(received.append)
    if len(received) != 1:
        raise RuntimeError("lookup must hand off exactly one result")
    return asdict(received[0])


@server.tool(structured_output=True)
def get_open_work_order(wo_id: str) -> dict[str, object]:
    """Look up a work order in the in-memory test data."""
    return _lookup_response(lambda receive: _session.publish_open_work_order(wo_id, receive))


@server.tool(structured_output=True)
def get_caller_history(caller_phone: str) -> dict[str, object]:
    """Look up a caller in the in-memory test data."""
    return _lookup_response(lambda receive: _session.publish_caller_history(caller_phone, receive))


@server.tool(structured_output=True)
def report_hazard() -> dict[str, object]:
    """Latch an already-detected hazard and request a simulated human handoff."""
    return {"directive": _session.report_hazard()}


if __name__ == "__main__":
    server.run(transport="stdio")
