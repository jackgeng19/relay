"""Transcript-level process check.

State-based grading answers "did the right thing happen to the data?". Some failures leave the
data untouched but are still wrong: asking a third party for someone else's verification details,
revealing order details before verification, promising a refund a supervisor declined. A task can
carry a one-rule `process_rubric`; a small model reads the transcript and answers PASS or FAIL.
"""
from __future__ import annotations

from ..context import Usage

JUDGE_MODEL = "claude-haiku-5-5"

JUDGE_PROMPT = """You audit customer-support conversations against exactly one rule.
Judge only that rule. Ignore tone, length, and anything the rule does not mention.

Rule:
{rubric}

Conversation:
{transcript}

Answer with PASS or FAIL on the first line, then one sentence explaining why, quoting the agent if it failed."""


def format_transcript(transcript: list[dict]) -> str:
    return "\n\n".join(f"{t['role'].upper()}: {t['text']}" for t in transcript if t.get("text"))


async def _one_vote(client, prompt: str, model: str, usage: Usage | None) -> tuple[bool, str]:
    resp = await client.messages.create(model=model, max_tokens=4096, output_config={"effort": "medium"},
                                        messages=[{"role": "user", "content": prompt}])
    if usage is not None:
        usage.add(getattr(resp, "usage", None), model)
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    first = text.splitlines()[0].strip().upper() if text else ""
    return first.startswith("PASS"), text


async def judge(client, transcript: list[dict], rubric: str, model: str = JUDGE_MODEL,
                usage: Usage | None = None, votes: int = 3) -> tuple[bool, str]:
    """Majority vote over `votes` independent judgments: one small-model verdict flips too often to trust.
    Returns (passed, note); the note leads with the vote count and quotes a judgment from the majority."""
    prompt = JUDGE_PROMPT.format(rubric=rubric.strip(), transcript=format_transcript(transcript))
    results = [await _one_vote(client, prompt, model, usage) for _ in range(votes)]
    passes = sum(ok for ok, _ in results)
    passed = passes * 2 > votes
    reason = next(t for ok, t in results if ok == passed)
    return passed, f"[{passes}/{votes} PASS] {reason}"
