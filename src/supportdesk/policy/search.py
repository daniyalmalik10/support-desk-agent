"""Keyword search over the shop's policy documents.

The policy set is a handful of short Markdown files, so BM25 over their sections is enough and needs
no embedding model or vector database (both would cost quota or memory on the free tier). For a
larger corpus, the MCP server can delegate to the grounded-doc-qa service instead.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

DOCS_DIR = Path(__file__).parent / "docs"
_TOKEN = re.compile(r"[a-z0-9€]+")
_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "if",
        "in",
        "is",
        "it",
        "my",
        "of",
        "on",
        "or",
        "the",
        "to",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "you",
        "your",
        "me",
        "we",
        "our",
        "this",
        "that",
    ]
)
# A few domain synonyms, so "send back" finds the returns section and "money back" finds refunds.
_SYNONYMS = {
    "send": ["return"],
    "back": ["return", "refund"],
    "money": ["refund"],
    "reimburse": ["refund"],
    "broken": ["defect", "warranty"],
    "faulty": ["defect", "warranty"],
    "guarantee": ["warranty"],
    "delivery": ["shipping"],
    "parcel": ["shipping", "delivery"],
    "package": ["parcel", "shipping"],
    "cost": ["costs"],
    "price": ["costs"],
    "cancel": ["cancelling", "cancelled"],
    "long": ["window", "days"],
    "until": ["within"],
}


@dataclass(frozen=True)
class Section:
    source: str
    heading: str
    text: str


@dataclass(frozen=True)
class Hit:
    section: Section
    score: float


def _stem(token: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(token) > len(suffix) + 3 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def tokenize(text: str) -> list[str]:
    out: list[str] = []
    for tok in _TOKEN.findall(text.lower()):
        if tok in _STOP:
            continue
        out.append(_stem(tok))
        out.extend(_stem(s) for s in _SYNONYMS.get(tok, []))
    return out


def load_sections(directory: Path = DOCS_DIR) -> list[Section]:
    sections: list[Section] = []
    for path in sorted(directory.glob("*.md")):
        title, heading = path.stem, ""
        lines: list[str] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
            elif line.startswith("## "):
                if heading and lines:
                    sections.append(Section(path.name, f"{title} › {heading}", " ".join(lines)))
                heading, lines = line[3:].strip(), []
            elif line.strip():
                lines.append(line.strip())
        if heading and lines:
            sections.append(Section(path.name, f"{title} › {heading}", " ".join(lines)))
    return sections


class PolicyIndex:
    def __init__(self, sections: list[Section], *, k1: float = 1.4, b: float = 0.75) -> None:
        self.sections = sections
        self._docs = [Counter(tokenize(f"{s.heading} {s.text}")) for s in sections]
        self._lengths = [sum(d.values()) for d in self._docs]
        self._avg = sum(self._lengths) / max(len(self._lengths), 1)
        df: Counter[str] = Counter()
        for d in self._docs:
            df.update(d.keys())
        n = len(sections)
        self._idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self._k1, self._b = k1, b

    @classmethod
    def default(cls) -> PolicyIndex:
        return cls(load_sections())

    def search(self, query: str, k: int = 3) -> list[Hit]:
        terms = set(tokenize(query))
        hits: list[Hit] = []
        for section, doc, length in zip(self.sections, self._docs, self._lengths, strict=True):
            score = 0.0
            for t in terms:
                tf = doc.get(t, 0)
                if tf:
                    norm = tf + self._k1 * (1 - self._b + self._b * length / self._avg)
                    score += self._idf[t] * tf * (self._k1 + 1) / norm
            if score > 0:
                hits.append(Hit(section, score))
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:k]


def format_hits(hits: list[Hit]) -> str:
    if not hits:
        return "No policy section matches this question."
    return "\n\n".join(f"[{h.section.source} › {h.section.heading.split(' › ')[-1]}]\n{h.section.text}" for h in hits)
