"""Simulated customer: a second model plays the customer from a private brief.

Roles are flipped from the simulator's point of view: the agent's replies arrive as `user`
messages and the simulator's own lines are `assistant` messages.
"""
from __future__ import annotations

from ..agent import supports_fallbacks
from ..context import Usage

STOP = "###STOP###"
SIM_MODEL = "claude-sonnet-5-5"

SIM_PROMPT = """You are role-playing a customer chatting with Northwind Outfitters support (an outdoor-gear store).
Stay in character. Write only the customer's next chat message: one or two short, natural sentences.

Your private brief:
{brief}

Rules:
- Share details (email, ZIP code, order number) only when the agent asks for them or when it is natural.
- Do not invent facts that are not in your brief. If asked something your brief does not cover, say you don't know.
- If the agent asks you to confirm an action that matches your goal, confirm it.
- Push back once if the agent refuses, but accept a clear policy explanation.
- When your goal is done, or the agent has clearly explained it cannot be done, end the chat by writing
  only {stop}"""


class UserSimulator:
    def __init__(self, client, brief: str, model: str = SIM_MODEL, effort: str = "low", use_fallbacks: bool = True):
        self.client, self.model, self.effort, self.use_fallbacks = client, model, effort, use_fallbacks
        self.system = SIM_PROMPT.format(brief=brief.strip(), stop=STOP)
        self.messages: list = [{"role": "user", "content": "(The support chat window has opened. Write your first message.)"}]
        self.usage = Usage(model=model)
        self.done = False

    async def _speak(self) -> str:
        kwargs = dict(model=self.model, max_tokens=2048, system=self.system, messages=self.messages,
                      output_config={"effort": self.effort})
        if self.use_fallbacks and supports_fallbacks(self.model):
            resp = await self.client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                                          fallbacks="default", **kwargs)
        else:
            resp = await self.client.messages.create(**kwargs)
        self.usage.add(getattr(resp, "usage", None), getattr(resp, "model", None) or self.model)
        self.messages.append({"role": "assistant", "content": resp.content})
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
        if STOP in text:
            self.done = True
            text = text.replace(STOP, "").strip()
        return text

    async def first(self) -> str:
        return await self._speak()

    async def reply(self, agent_text: str) -> str:
        self.messages.append({"role": "user", "content": agent_text or "(no reply)"})
        return await self._speak()
