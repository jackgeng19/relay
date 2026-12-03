"""HTTP service: chat sessions plus a supervisor approval queue.

  POST /sessions                      -> {"session_id"}
  POST /sessions/{id}/messages        {"text"}  -> reply, or awaiting_approval with the pending call
  POST /sessions/{id}/approval        {"approve", "approver", "note"} -> resumes the session
  GET  /approvals                     -> every call waiting for a supervisor
  GET  /sessions/{id}                 -> state, usage, tool events
  GET  /sessions/{id}/audit           -> that session's audit entries
  GET  /healthz
"""
from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from typing import Callable

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .agent import DEFAULT_MODEL, Session
from .audit import AuditLog
from .hub import MCPHub, default_servers
from .tracing import make_tracer


class MessageIn(BaseModel):
    text: str


class ApprovalIn(BaseModel):
    approve: bool
    approver: str = "supervisor"
    note: str = ""


def create_app(db_path: str | None = None, client=None, hub_factory: Callable[[], MCPHub] | None = None,
               audit_path: str | None = None, traces_path: str | None = None,
               model: str = DEFAULT_MODEL, effort: str = "medium") -> FastAPI:
    state: dict = {"sessions": {}, "locks": {}}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            hub = hub_factory() if hub_factory else MCPHub(default_servers(db_path or os.environ["RELAY_DB"]))
            state["hub"] = await stack.enter_async_context(hub)
            if client is None:
                import anthropic
                state["client"] = anthropic.AsyncAnthropic()
            else:
                state["client"] = client
            state["audit"] = AuditLog(audit_path)
            state["tracer"] = make_tracer(traces_path)
            yield

    app = FastAPI(title="Relay", lifespan=lifespan)

    def get(sid: str) -> Session:
        s = state["sessions"].get(sid)
        if s is None:
            raise HTTPException(404, "no such session")
        return s

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "tools": sorted(state["hub"].tools)}

    @app.post("/sessions")
    async def new_session():
        s = Session(state["hub"], state["client"], model=model, effort=effort,
                    audit=state["audit"], tracer=state["tracer"])  # no approver: approvals go to the queue
        state["sessions"][s.id] = s
        state["locks"][s.id] = asyncio.Lock()
        return {"session_id": s.id}

    @app.post("/sessions/{sid}/messages")
    async def message(sid: str, body: MessageIn):
        s = get(sid)
        async with state["locks"][sid]:
            return asdict(await s.send(body.text))

    @app.post("/sessions/{sid}/approval")
    async def approval(sid: str, body: ApprovalIn):
        s = get(sid)
        if s._pending is None:
            raise HTTPException(409, "nothing is waiting for approval")
        async with state["locks"][sid]:
            return asdict(await s.decide(body.approve, body.approver, body.note))

    @app.get("/approvals")
    async def approvals():
        out = []
        for sid, s in state["sessions"].items():
            if s._pending:
                block, decision = s._pending
                out.append({"session_id": sid, "tool": block.name, "args": block.input, "reason": decision.reason})
        return out

    @app.get("/sessions/{sid}")
    async def session_info(sid: str):
        s = get(sid)
        return {"session_id": sid, "verified_customer": s.state.verified_customer,
                "awaiting_approval": s._pending is not None, "usage": s.usage.as_dict(),
                "tool_events": [asdict(e) for e in s.events]}

    @app.get("/sessions/{sid}/audit")
    async def session_audit(sid: str):
        get(sid)
        return state["audit"].for_session(sid)

    return app
