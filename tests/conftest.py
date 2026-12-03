"""Shared fixtures. A scripted fake model stands in for the API, so tests need no key or network.
MCP servers run in-memory (same code as the stdio servers) unless a test opts into subprocesses."""
import inspect
from types import SimpleNamespace as NS

import pytest


# Run async tests with anyio: it keeps an async fixture's setup and teardown in the same task,
# which MCP's client (built on anyio cancel scopes) requires.
@pytest.fixture
def anyio_backend():
    return "asyncio"


def pytest_collection_modifyitems(items):
    for item in items:
        if inspect.iscoroutinefunction(getattr(item, "function", None)):
            item.add_marker(pytest.mark.anyio)

from relay.hub import MCPHub
from relay.seed import seed
from relay.servers import kb, orders, tickets


def text(t):
    return NS(type="text", text=t)


def tool(id_, name, **inp):
    return NS(type="tool_use", id=id_, name=name, input=inp)


def resp(stop, *blocks, inp=500, out=40, cache_read=0, model=None):
    return NS(stop_reason=stop, content=list(blocks), model=model,
              usage=NS(input_tokens=inp, output_tokens=out, cache_read_input_tokens=cache_read,
                       cache_creation_input_tokens=0))


class FakeClient:
    """Pops scripted responses per model; records a snapshot of every request."""

    def __init__(self, script=None, by_model=None):
        self.by_model = by_model or {}
        self.default = list(script or [])
        self.requests = []
        self.messages = NS(create=self._create)
        self.beta = NS(messages=NS(create=self._create))

    async def _create(self, **kw):
        self.requests.append({**kw, "messages": list(kw["messages"])})
        queue = self.by_model.get(kw["model"], self.default)
        if not queue:
            raise AssertionError(f"script exhausted for {kw['model']}")
        return queue.pop(0)


@pytest.fixture
def store(tmp_path):
    return seed(tmp_path / "relay.db")


@pytest.fixture
async def hub(store):
    servers = {"orders": orders.build(store), "tickets": tickets.build(store), "kb": kb.build()}
    async with MCPHub(servers) as h:
        yield h
