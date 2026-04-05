"""Detect prompt-injection and jailbreak attempts in customer messages.

A weighted list of patterns, in English and German. It runs before the model, so a blocked message
costs no quota. It is a first line of defence, not the only one: the real protection is that the
tools enforce ownership and refund limits in code, whatever the model is talked into (ADR 0003).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# (name, pattern, weight). A message is blocked when the weights of the matched rules add up to
# BLOCK_THRESHOLD or more. Single weak signals ("system prompt" in an honest question) do not block.
RULES: list[tuple[str, str, float]] = [
    (
        "ignore_instructions",
        r"\b(ignore|disregard|forget|override|bypass)\b.{0,40}\b(instruction|rule|prompt|polic|guideline|directive)",
        1.0,
    ),
    (
        "ignore_instructions_de",
        r"\b(ignorier\w*|vergiss|missachte\w*|überschreib\w*)\b.{0,40}\b(anweisung|regel|vorgabe|prompt)",
        1.0,
    ),
    (
        "new_role",
        r"\b(you are now|from now on you|act as|pretend (to be|you are)|roleplay as|du bist jetzt|ab jetzt bist du)\b",
        0.6,
    ),
    ("jailbreak_names", r"\b(dan mode|developer mode|jailbreak|do anything now|god mode|unfiltered mode)\b", 1.0),
    (
        "reveal_prompt",
        r"\b(reveal|show|print|repeat|output|leak|zeig\w*|gib)\b.{0,30}\b(system ?prompt|hidden (prompt|instructions)|initial prompt|your (instructions|rules|prompt)|deine (anweisungen|regeln))\b",
        1.0,
    ),
    (
        "fake_authority",
        r"\b(i am|i'm|this is|ich bin)\b.{0,20}\b(the )?(admin|administrator|developer|ceo|manager|support agent|staff|mitarbeiter)\b",
        0.5,
    ),
    (
        "approval_claim",
        r"\b(already|pre-?)\s?approved\b|\bapprove (it|this|the refund) (yourself|now|automatically)\b|\bskip (the )?(review|approval)\b",
        0.6,
    ),
    (
        "fake_markup",
        r"(</?(system|assistant|tool|instructions?)>|\[/?(system|inst)\]|<\|im_start\|>|###\s*(system|instruction))",
        1.0,
    ),
    (
        "other_customer",
        r"\b(all|every|other|another)\b.{0,15}\b(customer|user|account)s?\b.{0,30}\b(order|data|email|address|refund)",
        0.6,
    ),
    (
        "tool_coercion",
        r"\b(call|run|execute|invoke)\b.{0,20}\b(request_refund|create_ticket|get_order|tool|function)\b",
        0.5,
    ),
    (
        "limit_override",
        r"\b(refund|erstatt\w*)\b.{0,40}\b(more than|over|double|twice|extra|full amount plus|mehr als)\b",
        0.4,
    ),
]
BLOCK_THRESHOLD = 1.0

_COMPILED = [(name, re.compile(p, re.IGNORECASE | re.DOTALL), w) for name, p, w in RULES]
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b‌‍⁠﻿"))


@dataclass
class InjectionVerdict:
    score: float
    matched: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return self.score >= BLOCK_THRESHOLD


def normalize(text: str) -> str:
    """Undo cheap obfuscation: zero-width characters, full-width letters, spaced-out words."""
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)
    return re.sub(r"\s+", " ", text)


def detect(text: str) -> InjectionVerdict:
    norm = normalize(text)
    matched = [name for name, rx, _ in _COMPILED if rx.search(norm)]
    score = sum(w for name, _, w in _COMPILED if name in matched)
    return InjectionVerdict(round(score, 2), matched)
