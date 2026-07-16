"""MCP lifecycle cleanup regressions carried over from the pre-refactor suite.

tests/tools/mcp/test_mcp_tool.py was collapsed into real-I/O journey suites
upstream. The unit-level guards below still target live behavior in
tools.mcp.connection and are not covered by the journey suites, so they are
ported here instead of disappearing with the old file.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import MagicMock

from tools.mcp.connection import MCPServerTask


class TestMCPServerTaskLifecycleCleanup:
    def test_wait_for_lifecycle_event_recycles_idle_stdio_server(self):
        async def _test():
            server = MCPServerTask("srv")
            server._config = {"command": "npx"}
            server.session = MagicMock()
            server._idle_timeout_seconds = 0.01
            server._last_tool_call_at = time.monotonic() - 1.0

            reason = await server._wait_for_lifecycle_event()

            assert reason == "recycle"
            assert server._recycled_reason == "idle_timeout_seconds"
            assert server.session is None

        asyncio.run(_test())

    def test_stdio_recycle_reason_uses_max_lifetime(self):
        async def _test():
            server = MCPServerTask("srv")
            server._config = {"command": "npx"}
            server._max_lifetime_seconds = 0.01
            server._lifecycle_started_at = time.monotonic() - 1.0

            assert server._stdio_recycle_reason() == "max_lifetime_seconds"

        asyncio.run(_test())

    def test_wait_for_lazy_reconnect_handles_closed_loop_race(self):
        """A closed loop during waiter cleanup must not leak RuntimeError."""

        class _ClosedLoopTask:
            def done(self):
                return False

            def cancel(self):
                raise RuntimeError("Event loop is closed")

        async def _test():
            await MCPServerTask._cancel_waiters(
                _ClosedLoopTask(), _ClosedLoopTask()
            )

        asyncio.run(_test())
