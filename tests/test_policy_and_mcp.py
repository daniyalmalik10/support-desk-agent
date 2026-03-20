from __future__ import annotations

from contextlib import AsyncExitStack

import pytest

from supportdesk.config import Settings
from supportdesk.policy.search import PolicyIndex, load_sections, tokenize
from supportdesk.service import load_policy_tools_over_mcp


def test_sections_are_loaded() -> None:
    sections = load_sections()
    assert {s.source for s in sections} >= {"returns.md", "refunds.md", "shipping.md", "warranty.md"}


@pytest.mark.parametrize(
    ("question", "source", "heading"),
    [
        ("How long do I have to return an item?", "returns.md", "Return window"),
        ("How long until my refund arrives?", "refunds.md", "How refunds are paid"),
        ("What does delivery cost?", "shipping.md", "Shipping costs"),
        ("My parcel never arrived", "shipping.md", "Late or lost parcels"),
        ("Is there a guarantee on monitors?", "warranty.md", "Manufacturer warranty"),
    ],
)
def test_search_finds_the_right_section(question: str, source: str, heading: str) -> None:
    top = PolicyIndex.default().search(question, k=3)
    assert any(h.section.source == source and h.section.heading.endswith(heading) for h in top)


def test_tokenize_stems_and_expands() -> None:
    assert "return" in tokenize("send it back")
    assert "the" not in tokenize("the returns")


@pytest.mark.asyncio
async def test_policy_tool_over_real_mcp_stdio() -> None:
    """Starts the MCP server as a subprocess, like the app does."""
    async with AsyncExitStack() as stack:
        tools = await load_policy_tools_over_mcp(stack, Settings(_env_file=None))
        [tool] = tools
        assert tool.name == "search_policy"
        result = await tool.ainvoke({"question": "Can gift cards be returned?"})
        assert "Gift cards" in str(result)


def test_mcp_tool_function_local_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from supportdesk.policy import mcp_server

    monkeypatch.delenv("SUPPORTDESK_POLICY_BACKEND", raising=False)
    assert "30 days" in mcp_server.search_policy("How long is the return window?")


def test_docqa_backend_falls_back_to_local_when_down(monkeypatch: pytest.MonkeyPatch) -> None:
    from supportdesk.policy import mcp_server

    monkeypatch.setenv("SUPPORTDESK_POLICY_BACKEND", "docqa")
    monkeypatch.setenv("SUPPORTDESK_DOCQA_URL", "http://127.0.0.1:9")  # nothing listens here
    assert "30 days" in mcp_server.search_policy("How long is the return window?")


def test_docqa_backend_formats_cited_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from supportdesk.policy import mcp_server

    body = {
        "answerable": True,
        "answer": "You have 30 days. [1]",
        "citations": [{"marker": 1, "filename": "returns.md", "location": "§ Return window", "quote": "30 days"}],
    }
    monkeypatch.setattr(
        httpx, "post", lambda *a, **k: httpx.Response(200, json=body, request=httpx.Request("POST", "x"))
    )
    monkeypatch.setenv("SUPPORTDESK_POLICY_BACKEND", "docqa")
    out = mcp_server.search_policy("return window?")
    assert out.startswith("You have 30 days. [1]")
    assert '[1] returns.md (§ Return window): "30 days"' in out


def test_text_of_content_blocks() -> None:
    from supportdesk.messages import text_of

    assert text_of([{"type": "text", "text": "a"}, {"type": "image"}, "b"]) == "a\nb"
    assert text_of("plain") == "plain"
