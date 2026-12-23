"""Lightweight stdlib-only MCP stdio client for probes and demos.

``memweave serve`` is implemented with the Python standard library only.  This
client mirrors the small subset of the official SDK client interface used by
``memweave probe``, ``memweave demo`` and ``check --probe`` so runtime paths do
not import ``mcp`` or ``pydantic``.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
from dataclasses import dataclass
from typing import Any

DEFAULT_PROTOCOL_VERSION = "2025-11-25"


@dataclass
class ToolInfo:
    name: str


@dataclass
class ListToolsResult:
    tools: list[ToolInfo]


@dataclass
class CallToolResult:
    is_error: bool
    content: list[dict[str, Any]]
    structured_content: dict[str, Any] | None
    raw: dict[str, Any]


class StdioMCPClient:
    """Async stdio JSON-RPC 2.0 MCP client with zero third-party dependencies."""

    def __init__(
        self,
        server: dict[str, Any],
        *,
        read_timeout: float = 10.0,
        cwd: str | None = None,
    ):
        self.server = dict(server)
        self.read_timeout = float(read_timeout)
        self.cwd = cwd
        self.protocol_version = DEFAULT_PROTOCOL_VERSION
        self._process: subprocess.Popen | None = None
        self._next_id = 0
        self._stderr_lines: list[str] = []
        self._stderr_thread: threading.Thread | None = None

    def _log_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        try:
            for line in process.stderr:
                self._stderr_lines.append(line.decode("utf-8", "replace").rstrip("\r\n"))
        except OSError:
            pass

    def _send(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise RuntimeError("MCP stdio client is not connected.")
        payload = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        process.stdin.write(payload)
        process.stdin.flush()

    async def _read_line(self, timeout: float) -> bytes:
        process = self._process
        if process is None or process.stdout is None:
            raise RuntimeError("MCP stdio client is not connected.")
        return await asyncio.wait_for(
            asyncio.to_thread(process.stdout.readline), timeout=timeout,
        )

    async def _request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        limit = self.read_timeout if timeout is None else float(timeout)
        while True:
            raw = await self._read_line(limit)
            if not raw:
                raise RuntimeError(
                    f"MCP server closed stdout before replying to {method}: "
                    + " | ".join(self._stderr_lines[-5:])
                )
            try:
                response = json.loads(raw.decode("utf-8"))
            except (UnicodeError, ValueError) as error:
                raise RuntimeError(f"MCP server emitted invalid JSON: {raw[:200]!r}") from error
            if not isinstance(response, dict) or response.get("id") != request_id:
                continue
            if "error" in response:
                raise RuntimeError(f"MCP {method} failed: {response['error']}")
            result = response.get("result")
            return result if isinstance(result, dict) else {}

    async def __aenter__(self) -> "StdioMCPClient":
        command = self.server.get("command")
        if not isinstance(command, str) or not command:
            raise RuntimeError("MCP server command is required.")
        args = [str(item) for item in self.server.get("args", [])]
        env = {**os.environ}
        extra_env = self.server.get("env")
        if isinstance(extra_env, dict):
            env.update({str(key): str(value) for key, value in extra_env.items()})
        cwd = self.cwd if self.cwd is not None else self.server.get("cwd")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self._process = subprocess.Popen(
            [command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            creationflags=creationflags,
        )
        try:
            self._stderr_thread = threading.Thread(target=self._log_stderr, daemon=True)
            self._stderr_thread.start()
            initialized = await self._request(
                "initialize",
                {
                    "protocolVersion": DEFAULT_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "memweave-stdlib-client", "version": "1"},
                },
                timeout=self.read_timeout,
            )
            negotiated = initialized.get("protocolVersion")
            if isinstance(negotiated, str) and negotiated:
                self.protocol_version = negotiated
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            self.close()
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except Exception:
            try:
                process.kill()
                process.wait(timeout=5)
            except Exception:
                pass
        for stream in (process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass

    async def list_tools(self) -> ListToolsResult:
        result = await self._request("tools/list", {}, timeout=self.read_timeout)
        tools = [
            ToolInfo(name=item["name"])
            for item in (result.get("tools") or [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        ]
        return ListToolsResult(tools=tools)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> CallToolResult:
        result = await self._request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            timeout=timeout,
        )
        content = result.get("content")
        structured = result.get("structuredContent")
        return CallToolResult(
            is_error=bool(result.get("isError")),
            content=content if isinstance(content, list) else [],
            structured_content=structured if isinstance(structured, dict) else None,
            raw=result,
        )
