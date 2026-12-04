"""The sandbox tools as a minimal MCP server over stdio.

Enough of the protocol to be driven by a real MCP client (initialize, tools/list,
tools/call, ping), written directly against JSON-RPC so the project has no runtime
dependency on an MCP SDK. It exists so the proxy has something to stand in front of
in tests and demos.
"""

from __future__ import annotations

import json
import sys
from typing import IO, Any

from faultline import __version__
from faultline.clock import SystemClock
from faultline.core import ToolRequest, TransportError
from faultline.sandbox.backend import SandboxBackend
from faultline.sandbox.contracts import CONTRACTS
from faultline.sandbox.world import build_world

PROTOCOL_VERSION = "2025-06-18"


def _tools() -> list[dict[str, Any]]:
    return [
        {
            "name": c.name,
            "description": c.description,
            "inputSchema": c.args.model_json_schema(),
        }
        for c in CONTRACTS.values()
    ]


def handle(backend: SandboxBackend, message: dict[str, Any]) -> dict[str, Any] | None:
    """Answer one JSON-RPC message. Notifications get no answer."""
    method, msg_id = message.get("method"), message.get("id")
    if msg_id is None:
        return None
    params = message.get("params") or {}

    def ok(result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    if method == "initialize":
        return ok(
            {
                "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "faultline-sandbox", "version": __version__},
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": _tools()})
    if method == "tools/call":
        meta = params.get("_meta") or {}
        request = ToolRequest(
            name=str(params.get("name")),
            args=params.get("arguments") or {},
            call_id=str(msg_id),
            idempotency_key=meta.get("idempotencyKey"),
        )
        try:
            text, is_error = backend.call(request), False
        except TransportError as exc:
            text, is_error = json.dumps(exc.to_payload()), True
        return ok({"content": [{"type": "text", "text": text}], "isError": is_error})
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def serve(stdin: IO[str] | None = None, stdout: IO[str] | None = None) -> None:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    world, seed = build_world()
    backend = SandboxBackend(world, seed, SystemClock())
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        reply = handle(backend, message)
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()
