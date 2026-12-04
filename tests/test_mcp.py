"""The proxy is tested as a black box: a real subprocess, real stdio, real JSON-RPC."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from faultline.clock import SystemClock
from faultline.mcp.demo_server import handle
from faultline.sandbox.backend import SandboxBackend
from faultline.sandbox.world import build_world

SERVER = [sys.executable, "-m", "faultline.cli", "demo-server"]

POLICY = """
rules:
  - fault: timeout_after_commit
    tool: issue_refund
    params: {timeout_s: 0.01}
  - fault: schema_drift
    tool: get_inventory
    times: null
    params: {rename: {available: quantity_available}}
  - fault: partial_page
    tool: list_orders
  - fault: stale_read
    tool: get_order
    after: 1
"""


class Client:
    """A bare JSON-RPC client over a subprocess's stdio."""

    def __init__(self, command: list[str]) -> None:
        self._proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1
        )
        self._next_id = 0

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        message = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params or {}}
        assert self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(json.dumps(message) + "\n")
        self._proc.stdin.flush()
        reply: dict[str, Any] = json.loads(self._proc.stdout.readline())
        assert reply["id"] == self._next_id
        return reply

    def tool(self, name: str, **arguments: Any) -> dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def data(self, name: str, **arguments: Any) -> dict[str, Any]:
        reply = self.tool(name, **arguments)
        body: dict[str, Any] = json.loads(reply["result"]["content"][0]["text"])
        return body["data"]  # type: ignore[no-any-return]

    def close(self) -> int:
        assert self._proc.stdin
        self._proc.stdin.close()
        return self._proc.wait(timeout=10)


@pytest.fixture
def proxied(tmp_path: Path) -> Iterator[tuple[Client, Path]]:
    policy, log = tmp_path / "policy.yaml", tmp_path / "faults.jsonl"
    policy.write_text(POLICY)
    client = Client(
        [sys.executable, "-m", "faultline.cli", "proxy", "--policy", str(policy),
         "--log", str(log), "--", *SERVER]
    )  # fmt: skip
    yield client, log
    assert client.close() == 0


def test_demo_server_speaks_enough_mcp() -> None:
    world, seed = build_world()
    backend = SandboxBackend(world, seed, SystemClock())

    def ask(method: str, **params: Any) -> dict[str, Any]:
        reply = handle(backend, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        assert reply is not None
        return reply

    assert ask("initialize", protocolVersion="2025-06-18")["result"]["capabilities"] == {
        "tools": {}
    }
    assert len(ask("tools/list")["result"]["tools"]) == 8
    assert ask("tools/call", name="cancel_order", arguments={"order_id": "O-1004"})["result"][
        "isError"
    ]
    assert ask("nope")["error"]["code"] == -32601
    assert handle(backend, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_proxy_relays_everything_it_does_not_understand(proxied: tuple[Client, Path]) -> None:
    client, _ = proxied
    assert client.request("initialize")["result"]["serverInfo"]["name"] == "faultline-sandbox"
    assert len(client.request("tools/list")["result"]["tools"]) == 8
    assert client.request("made/up")["error"]["code"] == -32601
    assert client.data("get_order", order_id="O-1001")["status"] == "delivered"


def test_proxy_loses_a_response_after_the_write_committed(proxied: tuple[Client, Path]) -> None:
    client, log = proxied
    lost = client.tool("issue_refund", order_id="O-1002", amount_cents=1500, reason="late")
    assert lost["error"] == {
        "code": -32001,
        "message": "request timed out",
        "data": {"type": "timeout", "message": "request timed out"},
    }
    assert client.data("get_order", order_id="O-1002")["refunded_cents"] == 1500

    event = json.loads(log.read_text().splitlines()[0])
    assert (event["fault"], event["applied"], event["committed"]) == (
        "timeout_after_commit",
        True,
        True,
    )


def test_proxy_rewrites_tool_results(proxied: tuple[Client, Path]) -> None:
    client, _ = proxied
    assert client.data("get_inventory", sku="SKU-TENT") == {
        "sku": "SKU-TENT",
        "quantity_available": 9,
    }
    first = client.data("list_orders", customer_id="C-2")
    assert (len(first["orders"]), first["next_cursor"], first["total"]) == (3, None, 7)
    assert client.data("list_orders", customer_id="C-2")["next_cursor"] == "3"


def test_proxy_stale_read_replays_what_it_saw_before_the_write(
    proxied: tuple[Client, Path],
) -> None:
    client, _ = proxied
    assert client.data("get_order", order_id="O-1010")["notes"] == []
    client.tool("add_order_note", order_id="O-1010", note="called")
    assert client.data("get_order", order_id="O-1010")["notes"] == []  # stale replay
    assert client.data("get_order", order_id="O-1010")["notes"] == ["called"]


def test_official_mcp_client_works_through_the_proxy(tmp_path: Path) -> None:
    """Interop: the reference SDK client cannot tell the proxy from a server."""
    pytest.importorskip("mcp")
    import asyncio

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    policy = tmp_path / "policy.yaml"
    policy.write_text(POLICY)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "faultline.cli", "proxy", "--policy", str(policy), "--", *SERVER],
    )

    async def run() -> tuple[int, dict[str, Any], dict[str, Any]]:
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            order = await session.call_tool("get_order", {"order_id": "O-1003"})
            stock = await session.call_tool("get_inventory", {"sku": "SKU-STOVE"})
            return (
                len(tools.tools),
                json.loads(order.content[0].text)["data"],
                json.loads(stock.content[0].text)["data"],
            )

    count, order, stock = asyncio.run(run())
    assert count == 8
    assert order["refunded_cents"] == 2000
    assert stock == {"sku": "SKU-STOVE", "quantity_available": 12}
