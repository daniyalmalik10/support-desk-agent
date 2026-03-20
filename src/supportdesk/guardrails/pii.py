"""Redact personal and payment data before it reaches the model, the logs or the traces.

Regular expressions plus checksums (Luhn for cards, mod-97 for IBANs) rather than an NER model:
the data that matters here has a fixed shape, and Presidio with a spaCy model would add hundreds
of megabytes to the image, which matters on a 0.5 GB free registry. See ADR 0003.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,3})?\b")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
# Phone numbers start with + or 0 and have at least 8 digits, so order numbers (4 digits) and
# prices never match.
_PHONE = re.compile(r"(?<![\w€])(?:\+|00|0)\d[\d /().-]{6,18}\d(?![\d€])")
_CVC = re.compile(r"\b(?:cvv|cvc|cvv2|security code|prüfnummer)\b\D{0,12}\d{3,4}\b", re.IGNORECASE)
_SECRET = re.compile(r"\b(?:password|passwort|pin)\b\s*(?:is|ist|:|=)\s*\S+", re.IGNORECASE)


def luhn_ok(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for i, ch in enumerate(digits):
        d = int(ch)
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def iban_ok(iban: str) -> bool:
    s = iban.replace(" ", "")
    if not 15 <= len(s) <= 34:
        return False
    moved = s[4:] + s[:4]
    return int("".join(str(int(ch, 36)) for ch in moved)) % 97 == 1


@dataclass
class Redaction:
    text: str
    found: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.found)


def redact(text: str) -> Redaction:
    found: list[str] = []

    def sub(pattern: re.Pattern[str], label: str, check: object = None) -> None:
        nonlocal text

        def repl(m: re.Match[str]) -> str:
            raw = m.group(0)
            if check is not None and not check(raw):  # type: ignore[operator]
                return raw
            found.append(label)
            return f"[{label}]"

        text = pattern.sub(repl, text)

    # Order matters: secrets and payment data first, so a card number is not half-eaten as a phone.
    sub(_SECRET, "SECRET")
    sub(_CVC, "CVC")
    sub(_CARD, "CARD", lambda s: luhn_ok(re.sub(r"\D", "", s)))
    sub(_IBAN, "IBAN", iban_ok)
    sub(_EMAIL, "EMAIL")
    sub(_PHONE, "PHONE")
    return Redaction(text, found)


def redact_deep(data: object) -> object:
    """Redact every string in a nested structure of dicts and lists."""
    if isinstance(data, str):
        return redact(data).text
    if isinstance(data, dict):
        return {k: redact_deep(v) for k, v in data.items()}
    if isinstance(data, list | tuple):
        return [redact_deep(v) for v in data]
    return data


def mask_for_tracing(*, data: object, **_: object) -> object:
    """Langfuse ``mask`` hook, applied to every input and output before it leaves the process."""
    return redact_deep(data)
