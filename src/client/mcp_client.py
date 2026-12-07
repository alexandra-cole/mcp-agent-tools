"""MCP host-side client: spawns the server as a child process and talks JSON-RPC over stdio.

Responsibilities
----------------
* Launch ``src/server/mcp_server.py`` with the current Python interpreter.
* Perform the MCP ``initialize`` handshake.
* Discover tools dynamically with ``session.list_tools()`` (nothing hard-coded).
* Translate MCP tool definitions (``inputSchema``) into OpenAI Chat Completions
  tool definitions: ``{"type": "function", "function": {name, description, parameters}}``.
* Dispatch ``session.call_tool()`` with a per-call timeout and return the text
  payload plus an error flag - never raising into the agent loop.
"""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[2]
SERVER_SCRIPT = ROOT / "src" / "server" / "mcp_server.py"
TOOL_CALL_TIMEOUT_S = 25.0


def _attr(obj: Any, *names: str, default: Any = None) -> Any:
    """Read a field that is camelCase in MCP SDK 1.x and snake_case in 2.x."""
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


@dataclass
class DiscoveredTool:
    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)

    def to_openai(self) -> dict[str, Any]:
        """MCP tool -> OpenAI Chat Completions function-tool schema."""
        schema = dict(self.input_schema or {})
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})
        schema.pop("title", None)
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": (self.description or "").strip()[:1024],
                "parameters": schema,
            },
        }


@dataclass
class ToolResult:
    text: str
    is_error: bool


class MCPToolClient:
    """Async context manager wrapping one stdio MCP session."""

    def __init__(self, server_script: Path = SERVER_SCRIPT) -> None:
        self.server_script = server_script
        self._stack: AsyncExitStack | None = None
        self.session: ClientSession | None = None
        self.tools: list[DiscoveredTool] = []
        self.server_name: str = ""

    def _server_params(self) -> StdioServerParameters:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        return StdioServerParameters(
            command=sys.executable, args=[str(self.server_script)], env=env, cwd=str(ROOT)
        )

    async def __aenter__(self) -> "MCPToolClient":
        self._stack = AsyncExitStack()
        try:
            read, write = await self._stack.enter_async_context(stdio_client(self._server_params()))
            self.session = await self._stack.enter_async_context(ClientSession(read, write))
            init = await self.session.initialize()
            info = _attr(init, "serverInfo", "server_info")
            self.server_name = getattr(info, "name", "") if info else ""
            await self.refresh_tools()
        except BaseException:
            await self._stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._stack:
            await self._stack.aclose()

    async def refresh_tools(self) -> list[DiscoveredTool]:
        """Dynamic discovery via the MCP tools/list request."""
        assert self.session is not None, "client not connected"
        listed = await self.session.list_tools()
        self.tools = [
            DiscoveredTool(
                name=t.name,
                description=t.description or "",
                input_schema=_attr(t, "inputSchema", "input_schema", default={}) or {},
            )
            for t in listed.tools
        ]
        return self.tools

    def openai_tools(self) -> list[dict[str, Any]]:
        return [t.to_openai() for t in self.tools]

    def tool_names(self) -> set[str]:
        return {t.name for t in self.tools}

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Invoke a tool on the server. Never raises; failures come back as ToolResult(is_error=True)."""
        assert self.session is not None, "client not connected"
        if name not in self.tool_names():
            return ToolResult(f'{{"ok": false, "error_type": "UNKNOWN_TOOL", "message": "No tool named {name!r}"}}', True)
        try:
            result = await asyncio.wait_for(self.session.call_tool(name, arguments), TOOL_CALL_TIMEOUT_S)
        except (asyncio.TimeoutError, TimeoutError):
            return ToolResult('{"ok": false, "error_type": "TIMEOUT", "message": "Tool call timed out"}', True)
        except Exception as exc:  # noqa: BLE001 - surface to the model, keep the loop alive
            return ToolResult(f'{{"ok": false, "error_type": "MCP_ERROR", "message": "{type(exc).__name__}"}}', True)

        parts = [getattr(c, "text", "") for c in (result.content or []) if getattr(c, "text", None)]
        text = "\n".join(parts) if parts else "{}"
        is_error = bool(_attr(result, "isError", "is_error", default=False)) or '"ok": false' in text
        return ToolResult(text, is_error)


async def discover_tools() -> list[DiscoveredTool]:
    """Convenience helper: connect, list tools, disconnect."""
    async with MCPToolClient() as client:
        return client.tools


if __name__ == "__main__":
    import json

    for tool in asyncio.run(discover_tools()):
        print(json.dumps(tool.to_openai(), indent=2))
