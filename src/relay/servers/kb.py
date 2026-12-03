"""MCP server: policy knowledge base with citable sections.

Run standalone over stdio:  python -m relay.servers.kb
"""
from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from ..kb import KnowledgeBase
from .orders import READ


def build(kb: KnowledgeBase | None = None) -> MCPServer:
    kb = kb or KnowledgeBase()
    srv = MCPServer("relay-kb", instructions="Northwind Outfitters support policies.")

    @srv.tool(annotations=READ)
    def search_kb(query: str) -> dict:
        """Search support policies. Each hit has a `cite` id (article#section) to quote in your reply."""
        hits = kb.search(query)
        return {"hits": hits} if hits else {"hits": [], "message": "No matching policy sections."}

    @srv.tool(annotations=READ)
    def read_article(article_id: str) -> dict:
        """Read a whole policy article by id (the part of a cite before '#')."""
        try:
            return {"article_id": article_id, "text": kb.read(article_id)}
        except KeyError as e:
            raise ToolError(str(e)) from e

    return srv


def main() -> None:
    build().run("stdio")


if __name__ == "__main__":
    main()
