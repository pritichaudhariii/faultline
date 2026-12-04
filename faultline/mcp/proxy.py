"""A transparent MCP stdio proxy with a fault injector in the middle.

    MCP client  <-- stdio -->  faultline proxy  <-- stdio -->  real MCP server

Every message is relayed untouched except ``tools/call`` requests, which go through
the same :class:`FaultInjector` the benchmark uses. Nothing in the client or the
server has to change: point the client's server command at
``faultline proxy --policy chaos.yaml -- <original command>``.

Tool calls are handled one at a time. Faults are counted per call, and a deterministic
count needs a defined order; a proxy used for testing can afford that.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import IO, Any

from faultline.clock import SystemClock
from faultline.core import ErrorKind, ToolRequest, Trace, TransportError
from faultline.injector import FaultInjector
from faultline.policy import Policy

UPSTREAM_TIMEOUT_S = 300.0
ERROR_CODES = {ErrorKind.TIMEOUT: -32001}
DEFAULT_ERROR_CODE = -32000


class _PassThrough(Exception):
    """The server's reply is not a text tool result; relay it as it is."""

    def __init__(self, response: dict[str, Any]) -> None:
        super().__init__("pass through")
        self.response = response


class _Upstream:
    """Transport for a single ``tools/call``: forwards the original message upstream."""

    def __init__(self, proxy: StdioProxy, message: dict[str, Any]) -> None:
        self._proxy = proxy
        self._message = message
        self.response: dict[str, Any] | None = None

    def call(self, request: ToolRequest) -> str:
        response = self._proxy.round_trip(self._message)
        self.response = response
        result = response.get("result")
        if isinstance(result, dict):
            for item in result.get("content") or []:
                if isinstance(item, dict) and item.get("type") == "text":
                    return str(item.get("text", ""))
        raise _PassThrough(response)


class _Router:
    """Lets one long-lived injector talk to a different upstream call each time."""

    def __init__(self) -> None:
        self.current: _Upstream | None = None

    def call(self, request: ToolRequest) -> str:
        assert self.current is not None
        return self.current.call(request)


class StdioProxy:
    def __init__(
        self,
        command: list[str],
        policy: Policy,
        *,
        client_in: IO[str],
        client_out: IO[str],
        log_path: Path | None = None,
    ) -> None:
        self._client_in = client_in
        self._client_out = client_out
        self._log_path = log_path
        self._out_lock = threading.Lock()
        self._in_lock = threading.Lock()
        self._call_lock = threading.Lock()
        self._pending: dict[str, queue.Queue[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._handlers: list[threading.Thread] = []
        self._router = _Router()
        self._trace = Trace(SystemClock())
        self._injector = FaultInjector(self._router, policy, SystemClock(), trace=self._trace)
        self._child = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1
        )

    # -- plumbing ---------------------------------------------------------------

    def _to_client(self, message: dict[str, Any] | str) -> None:
        line = message if isinstance(message, str) else json.dumps(message)
        with self._out_lock:
            self._client_out.write(line.rstrip("\n") + "\n")
            self._client_out.flush()

    def _to_server(self, message: dict[str, Any] | str) -> None:
        line = message if isinstance(message, str) else json.dumps(message)
        assert self._child.stdin is not None
        with self._in_lock:
            self._child.stdin.write(line.rstrip("\n") + "\n")
            self._child.stdin.flush()

    def round_trip(self, message: dict[str, Any]) -> dict[str, Any]:
        """Send a request upstream and wait for the response with the same id."""
        key = json.dumps(message["id"])
        box: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._pending[key] = box
        self._to_server(message)
        try:
            return box.get(timeout=UPSTREAM_TIMEOUT_S)
        except queue.Empty:
            raise TransportError(ErrorKind.TIMEOUT, "upstream server did not answer") from None
        finally:
            with self._pending_lock:
                self._pending.pop(key, None)

    def _pump_server(self) -> None:
        assert self._child.stdout is not None
        for line in self._child.stdout:
            box = None
            try:
                message = json.loads(line)
            except ValueError:
                message = None
            if isinstance(message, dict) and "id" in message and "method" not in message:
                with self._pending_lock:
                    box = self._pending.get(json.dumps(message["id"]))
            if box is not None and message is not None:
                box.put(message)
            else:
                self._to_client(line)

    # -- tool calls ---------------------------------------------------------------

    def _handle_call(self, message: dict[str, Any]) -> None:
        params = message.get("params") or {}
        request = ToolRequest(
            name=str(params.get("name")),
            args=params.get("arguments") or {},
            call_id=json.dumps(message["id"]),
        )
        upstream = _Upstream(self, message)
        with self._call_lock:
            self._router.current = upstream
            seen = len(self._trace.events)
            try:
                text = self._injector.call(request)
                reply = _with_text(upstream.response, message["id"], text)
            except _PassThrough as exc:
                reply = exc.response
            except TransportError as exc:
                reply = {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {
                        "code": ERROR_CODES.get(exc.kind, DEFAULT_ERROR_CODE),
                        "message": exc.message,
                        "data": exc.to_payload()["error"],
                    },
                }
            self._log(self._trace.events[seen:])
        self._to_client(reply)

    def _log(self, events: list[dict[str, Any]]) -> None:
        if self._log_path is None or not events:
            return
        with self._log_path.open("a", encoding="utf-8") as fh:
            for event in events:
                fh.write(json.dumps(event) + "\n")

    # -- main loop ----------------------------------------------------------------

    def run(self) -> int:
        pump = threading.Thread(target=self._pump_server, daemon=True)
        pump.start()
        for line in self._client_in:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self._to_server(line)
                continue
            if (
                isinstance(message, dict)
                and message.get("method") == "tools/call"
                and "id" in message
            ):
                handler = threading.Thread(target=self._handle_call, args=(message,))
                handler.start()
                self._handlers.append(handler)
            else:
                self._to_server(line)
        for handler in self._handlers:
            handler.join()
        assert self._child.stdin is not None
        self._child.stdin.close()
        code = self._child.wait()
        pump.join(timeout=5)
        return code


def _with_text(response: dict[str, Any] | None, msg_id: Any, text: str) -> dict[str, Any]:
    """The server's response with its first text item replaced by ``text``.

    When the injector answered without reaching the server (a replayed stale read),
    there is no response to edit and a plain text result is built instead.
    """
    if response is None or not isinstance(response.get("result"), dict):
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"content": [{"type": "text", "text": text}], "isError": False},
        }
    result = dict(response["result"])
    content = [dict(item) if isinstance(item, dict) else item for item in result.get("content", [])]
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            item["text"] = text
            break
    result["content"] = content
    if "structuredContent" in result:
        try:
            result["structuredContent"] = json.loads(text)
        except ValueError:
            del result["structuredContent"]
    return {**response, "result": result}


def run_proxy(command: list[str], policy: Policy, *, log_path: Path | None = None) -> int:
    proxy = StdioProxy(
        command, policy, client_in=sys.stdin, client_out=sys.stdout, log_path=log_path
    )
    return proxy.run()
