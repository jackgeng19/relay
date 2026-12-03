"""MCP hub: connects to several MCP servers and presents them to the agent as one tool set.

- Discovers tools from each server at startup (nothing is hard-coded in the agent).
- Converts MCP input schemas into Claude tool definitions with `strict: true`.
- Reads MCP tool annotations into a risk tier the policy engine uses.
- Routes each call to the server that owns the tool.
"""
from __future__ import annotations

import os
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

import mcp

KEEP_KEYS = {"type", "properties", "required", "items", "enum", "description"}


def _clean(schema: Any) -> Any:
    """Keep the JSON-schema subset strict tool use supports; drop pydantic titles/defaults."""
    if isinstance(schema, dict):
        out = {k: _clean(v) for k, v in schema.items() if k in KEEP_KEYS or k == "properties"}
        if "properties" in schema:
            out["properties"] = {name: _clean(p) for name, p in schema["properties"].items()}
        if out.get("type") == "object":
            out["additionalProperties"] = False
            out["required"] = sorted(out.get("properties", {}))
        return out
    if isinstance(schema, list):
        return [_clean(s) for s in schema]
    return schema


def tier_of(annotations) -> str:
    """read | write | destructive, from MCP's readOnlyHint / destructiveHint."""
    if annotations is None:
        return "destructive"  # unknown tools get the strictest tier
    if getattr(annotations, "read_only_hint", None):
        return "read"
    if getattr(annotations, "destructive_hint", None) is False:
        return "write"
    return "destructive"  # per the MCP spec, destructiveHint defaults to true for non-read-only tools


@dataclass
class HubTool:
    name: str
    server: str
    description: str
    input_schema: dict
    tier: str

    def to_claude(self) -> dict:
        return {"name": self.name, "description": self.description,
                "input_schema": self.input_schema, "strict": True}


def stdio_server(module: str, db_path: str | None = None, extra_env: dict | None = None) -> mcp.StdioServerParameters:
    env = dict(os.environ)
    if db_path:
        env["RELAY_DB"] = str(db_path)
    env.update(extra_env or {})
    return mcp.StdioServerParameters(command=sys.executable, args=["-m", module], env=env)


def default_servers(db_path: str) -> dict:
    return {
        "orders": stdio_server("relay.servers.orders", db_path),
        "tickets": stdio_server("relay.servers.tickets", db_path),
        "kb": stdio_server("relay.servers.kb"),
    }


class MCPHub:
    """`servers` maps a name to anything mcp.Client accepts: stdio params, or an MCPServer (in-memory)."""

    def __init__(self, servers: dict[str, Any]):
        self.servers = servers
        self.tools: dict[str, HubTool] = {}
        self._clients: dict[str, mcp.Client] = {}
        self._stack: AsyncExitStack | None = None

    async def __aenter__(self) -> "MCPHub":
        self._stack = AsyncExitStack()
        try:
            for name, spec in self.servers.items():
                client = await self._stack.enter_async_context(mcp.Client(spec))
                self._clients[name] = client
                for t in (await client.list_tools()).tools:
                    if t.name in self.tools:
                        raise ValueError(f"tool name collision: {t.name} ({self.tools[t.name].server} vs {name})")
                    self.tools[t.name] = HubTool(t.name, name, t.description or "", _clean(t.input_schema),
                                                 tier_of(t.annotations))
        except BaseException:
            await self._stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        if self._stack:
            await self._stack.aclose()

    def claude_tools(self) -> list[dict]:
        return [t.to_claude() for t in sorted(self.tools.values(), key=lambda t: t.name)]  # stable order for caching

    async def call(self, name: str, args: dict) -> tuple[str, bool]:
        """Returns (text, is_error). Unknown tools come back as errors, not exceptions."""
        tool = self.tools.get(name)
        if tool is None:
            return f"Unknown tool {name!r}.", True
        result = await self._clients[tool.server].call_tool(name, args)
        text = "\n".join(c.text for c in getattr(result, "content", []) if getattr(c, "type", "") == "text")
        return text, bool(getattr(result, "is_error", False))
