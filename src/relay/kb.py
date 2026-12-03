"""Knowledge-base retrieval: BM25 over markdown sections, returning citable section IDs.

Small on purpose: no embeddings service to run, deterministic results, and every hit carries an
`article#section` citation the agent is required to quote back.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

KB_DIR = Path(__file__).parent / "kb"
STOP = set("a an the and or of to in on for is are be can with by it this that as at from not do you your if".split())


def _tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9$]+", text.lower()) if t not in STOP]


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


@dataclass
class Section:
    article: str
    title: str
    heading: str
    text: str

    @property
    def cite(self) -> str:
        return f"{self.article}#{_slug(self.heading)}"


class KnowledgeBase:
    def __init__(self, kb_dir: Path = KB_DIR, k1: float = 1.4, b: float = 0.75):
        self.sections: list[Section] = []
        self.articles: dict[str, str] = {}
        for p in sorted(Path(kb_dir).glob("*.md")):
            raw = p.read_text()
            self.articles[p.stem] = raw
            title = raw.splitlines()[0].lstrip("# ").strip()
            for m in re.finditer(r"^## (.+?)\n(.*?)(?=^## |\Z)", raw, re.M | re.S):
                self.sections.append(Section(p.stem, title, m.group(1).strip(), " ".join(m.group(2).split())))
        self.k1, self.b = k1, b
        self._docs = [_tokens(f"{s.title} {s.heading} {s.text}") for s in self.sections]
        self._avg = sum(map(len, self._docs)) / max(1, len(self._docs))
        df = Counter(t for d in self._docs for t in set(d))
        n = len(self._docs)
        self._idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def search(self, query: str, k: int = 4) -> list[dict]:
        q = _tokens(query)
        scored = []
        for s, d in zip(self.sections, self._docs):
            tf = Counter(d)
            score = sum(self._idf.get(t, 0) * tf[t] * (self.k1 + 1) /
                        (tf[t] + self.k1 * (1 - self.b + self.b * len(d) / self._avg)) for t in q if t in tf)
            if score > 0:
                scored.append((score, s))
        scored.sort(key=lambda x: -x[0])
        return [{"cite": s.cite, "article": s.title, "section": s.heading, "text": s.text,
                 "score": round(sc, 2)} for sc, s in scored[:k]]

    def read(self, article_id: str) -> str:
        if article_id not in self.articles:
            raise KeyError(f"No article {article_id!r}. Known: {sorted(self.articles)}")
        return self.articles[article_id]
