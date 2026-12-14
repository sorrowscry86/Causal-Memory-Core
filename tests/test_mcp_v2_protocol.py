"""MCP SDK v2 protocol surface: the real Server object, driven in memory by the v2 Client.

Covers the 2026-07-28 handshake-free protocol, result shapes (is_error), role
filtering through the request scope, and the unknown-tool protocol error.
"""

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

mcp = pytest.importorskip("mcp")
if not hasattr(mcp, "Client"):  # pragma: no cover - v1 SDK installed
    pytest.skip("requires mcp>=2", allow_module_level=True)

from mcp import Client, MCPError  # noqa: E402

import mcp_server  # noqa: E402
from cmc_auth import CURRENT_PRINCIPAL  # noqa: E402

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class _Core:
    def __init__(self):
        self.events = []

    def add_event(self, text):
        self.events.append(text)

    def add_event_once(self, text, key):
        self.events.append(text)
        return True

    def get_context(self, q):
        return f"Initially, {q}."


@pytest.fixture
def core(monkeypatch):
    c = _Core()
    monkeypatch.setattr(mcp_server, "memory_core", c)
    monkeypatch.setattr(mcp_server, "REQUIRE_AUTH", False)
    return c


async def test_negotiates_2026_protocol_and_lists_tools(core):
    async with Client(mcp_server.server) as c:
        assert c.protocol_version == "2026-07-28"
        names = [t.name for t in (await c.list_tools()).tools]
        assert names == ["add_event", "query", "run_memory_maintenance", "query_as_ref",
                         "add_event_chain"]


async def test_call_tool_success_and_validation_error(core):
    async with Client(mcp_server.server) as c:
        ok = await c.call_tool("add_event", {"effect": "deployed build 7"})
        assert ok.is_error is False and "Event logged" in ok.content[0].text
        assert core.events == ["deployed build 7"]
        bad = await c.call_tool("add_event", {})
        assert bad.is_error is True and "'effect' parameter is required" in bad.content[0].text


async def test_unknown_tool_is_protocol_error(core):
    async with Client(mcp_server.server) as c:
        with pytest.raises(MCPError) as exc:
            await c.call_tool("nope", {})
        assert "Unknown tool" in str(exc.value)


async def test_auth_filters_tools_by_role(core, monkeypatch):
    monkeypatch.setattr(mcp_server, "REQUIRE_AUTH", True)
    reader = SimpleNamespace(name="r", role="read", can=lambda need: need == "read")
    tok = CURRENT_PRINCIPAL.set(reader)
    try:
        async with Client(mcp_server.server) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert names and names <= {"query", "query_as_ref"}
            denied = await c.call_tool("add_event", {"effect": "x"})
            assert denied.is_error is True and "forbidden" in denied.content[0].text
    finally:
        CURRENT_PRINCIPAL.reset(tok)


async def test_no_principal_sees_nothing(core, monkeypatch):
    monkeypatch.setattr(mcp_server, "REQUIRE_AUTH", True)
    async with Client(mcp_server.server) as c:
        assert (await c.list_tools()).tools == []
        r = await c.call_tool("query", {"query": "x"})
        assert r.is_error is True and "unauthorized" in r.content[0].text
