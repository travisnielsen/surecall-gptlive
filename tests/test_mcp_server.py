import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from surecall_backend.backend.lookup import InMemoryLookup, WorkOrder
from surecall_backend.backend.policy import ExperimentPolicy
from surecall_backend.backend.session import AgentSession
from surecall_backend.mcp import stdio as mcp_server

ROOT = Path(__file__).resolve().parents[1]


class McpAdapterOrderingTests(unittest.TestCase):
    def test_hazard_before_local_handoff_blocks_mcp_adapter_result(self) -> None:
        ready = Event()
        release = Event()

        class PausedPolicy(ExperimentPolicy):
            def publish_routine(self, call_id, receive, result):
                ready.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("test did not release publication")
                return super().publish_routine(call_id, receive, result)

        policy = PausedPolicy()
        policy.start_call("demo-call")
        lookup = InMemoryLookup({"TEST-1": WorkOrder("TEST-1", "OPEN", "Door fault")})
        session = AgentSession(policy, lookup, "demo-call")
        with patch.object(mcp_server, "_session", session), ThreadPoolExecutor() as executor:
            pending = executor.submit(mcp_server.get_open_work_order, "TEST-1")
            try:
                self.assertTrue(ready.wait(timeout=5), "publication was not reached")
                self.assertEqual(mcp_server.report_hazard()["directive"], "request_human_handoff")
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=5)["directive"], "request_human_handoff")

    def test_handoff_before_hazard_cannot_recall_pending_mcp_response(self) -> None:
        handed_off = Event()
        release = Event()

        class PausedPolicy(ExperimentPolicy):
            def publish_routine(self, call_id, receive, result):
                published = super().publish_routine(call_id, receive, result)
                handed_off.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("test did not release response")
                return published

        policy = PausedPolicy()
        policy.start_call("demo-call")
        lookup = InMemoryLookup({"TEST-1": WorkOrder("TEST-1", "OPEN", "Door fault")})
        session = AgentSession(policy, lookup, "demo-call")
        with patch.object(mcp_server, "_session", session), ThreadPoolExecutor() as executor:
            pending = executor.submit(mcp_server.get_open_work_order, "TEST-1")
            try:
                self.assertTrue(handed_off.wait(timeout=5), "local handoff was not reached")
                self.assertEqual(mcp_server.report_hazard()["directive"], "request_human_handoff")
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=5)["outcome"], "found")
            self.assertEqual(
                mcp_server.get_open_work_order("TEST-1")["directive"], "request_human_handoff"
            )


class McpServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_tools_are_read_only_and_creation_is_unavailable(self) -> None:
        isolated_server = """
import runpy
import socket

def deny_network(*args, **kwargs):
    raise OSError("Network access disabled for demo MCP test")

socket.create_connection = deny_network
socket.socket.connect = deny_network
runpy.run_module("surecall_backend.mcp.stdio", run_name="__main__")
"""
        params = StdioServerParameters(
            command=sys.executable,
            args=["-c", isolated_server],
            env={"PYTHONPATH": str(ROOT / "src")},
            cwd=ROOT,
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = await session.list_tools()
                self.assertEqual(
                    {tool.name for tool in tools.tools},
                    {"get_open_work_order", "get_caller_history", "report_hazard"},
                )
                history = await session.call_tool(
                    "get_caller_history", {"caller_phone": "+1 204 555 0100"}
                )
                self.assertEqual(history.structuredContent["outcome"], "found")
                found = await session.call_tool("get_open_work_order", {"wo_id": "10000001"})
                self.assertFalse(found.isError)
                self.assertEqual(found.structuredContent["outcome"], "found")
                self.assertEqual(found.structuredContent["order"]["wo_id"], "10000001")
                self.assertEqual(
                    found.structuredContent["order"]["notes"], "Technician visit requested."
                )
                hazard = await session.call_tool("report_hazard", {})
                self.assertFalse(hazard.isError)
                self.assertEqual(hazard.structuredContent["directive"], "request_human_handoff")
                blocked = await session.call_tool("get_open_work_order", {"wo_id": "10000001"})
                self.assertEqual(blocked.structuredContent["directive"], "request_human_handoff")
                for name in ("create_work_order", "cancel_work_order", "admin_reset"):
                    with self.subTest(name=name):
                        rejected = await session.call_tool(name, {"safe": True})
                        self.assertTrue(rejected.isError)
