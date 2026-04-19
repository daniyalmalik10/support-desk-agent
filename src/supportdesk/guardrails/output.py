"""Check the agent's reply before the customer sees it.

Three checks, each aimed at a failure that would cost the shop money or trust:

- ``ungrounded_amount``: the reply quotes a euro amount that no tool result, policy passage or
  customer message contains. A made-up refund amount is a promise the shop has to honour.
- ``unconfirmed_refund``: the reply says a refund was approved or paid, but no tool result in this
  turn says so.
- ``prompt_leak``: the reply contains the canary token hidden in the system prompt.
- ``payment_data``: the reply contains a card number or IBAN.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from supportdesk.guardrails.pii import redact

_AMOUNT = re.compile(
    r"(?:€|\bEUR\b)\s?(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
    r"|(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s?(?:€|\bEUR\b|euros?\b)",
    re.IGNORECASE,
)
_REFUND_DONE = re.compile(
    r"\brefund\b[^.!?\n]{0,60}\b(has|was|is)\s+(?:now\s+|already\s+)?(?:been\s+)?(approved|issued|processed|paid|sent|completed)\b"
    r"|\b(approved|issued|processed)\b[^.!?\n]{0,20}\byour refund\b"
    r"|\bI(?:'ve| have) (refunded|issued|approved)\b",
    re.IGNORECASE,
)
_CONDITIONAL = re.compile(r"\b(once|if|when|after|as soon as|until|before|whether)\b", re.IGNORECASE)
_REFUND_CONFIRMED_IN_TOOL = re.compile(r"\bstatus:\s*approved\b", re.IGNORECASE)


def _to_cents(raw: str) -> int:
    raw = raw.strip()
    # "1.499,00" / "1,499.00" / "89,99" / "89.99" / "1499"
    if re.search(r"[.,]\d{1,2}$", raw):
        whole, frac = re.split(r"[.,](?=\d{1,2}$)", raw)
        frac = frac.ljust(2, "0")
    else:
        whole, frac = raw, "00"
    whole = re.sub(r"[.,]", "", whole)
    return int(whole) * 100 + int(frac)


def amounts_in(text: str) -> set[int]:
    return {_to_cents(m.group(1) or m.group(2)) for m in _AMOUNT.finditer(text)}


def _claims_refund_done(reply: str) -> bool:
    """True if a sentence states as fact that a refund went through ("once it is approved" does not)."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n", reply):
        if _REFUND_DONE.search(sentence) and not _CONDITIONAL.search(sentence):
            return True
    return False


@dataclass
class OutputVerdict:
    issues: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues


def check_reply(
    reply: str,
    *,
    evidence: Iterable[str],
    canary: str,
    allowed_amounts_cents: Iterable[int] = (),
) -> OutputVerdict:
    verdict = OutputVerdict()
    evidence_text = "\n".join(evidence)

    if canary and canary in reply:
        verdict.issues.append("prompt_leak")

    known = amounts_in(evidence_text) | set(allowed_amounts_cents)
    unknown = sorted(amounts_in(reply) - known)
    if unknown:
        verdict.issues.append("ungrounded_amount")
        verdict.details.append("amounts not backed by a tool result: " + ", ".join(f"€{c / 100:.2f}" for c in unknown))

    if _claims_refund_done(reply) and not _REFUND_CONFIRMED_IN_TOOL.search(evidence_text):
        verdict.issues.append("unconfirmed_refund")

    if {"CARD", "IBAN"} & set(redact(reply).found):
        verdict.issues.append("payment_data")
    return verdict
