"""Helpers for message content, which is either a string or a list of content blocks."""

from __future__ import annotations

from typing import Any


def text_of(content: str | list[Any]) -> str:
    """Plain text of a message. MCP tools return content blocks ([{"type": "text", "text": ...}])."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "\n".join(parts)
